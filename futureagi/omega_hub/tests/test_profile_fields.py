"""What the publisher settings say: a refused field by its name, and a declined request for the badge."""

from __future__ import annotations

import pytest

from omega_hub.models import Publisher

pytestmark = pytest.mark.django_db

PROFILE = "/omega-hub/v1/publishers/c-test"
PUBLISHER = "/omega-hub/v1/review/publishers/c-test"
GOOD = {
    "displayName": "Carol's Boats",
    "bio": "Tides and winds.",
    "website": "https://boats.example.com/hub?from=omega",
    "githubLogin": "carol-boats",
}


def _save(world, **changed):
    return world.c.patch(PROFILE, {**GOOD, **changed}, format="json")


@pytest.mark.parametrize(
    ("field", "values", "says"),
    [
        ("displayName", ["", "   ", "x" * 61, None, 7], "1 to 60 characters"),
        ("displayName", ["Verified Boats"], 'reserved word "Verified"'),
        ("bio", ["x" * 161, None, ["x"]], "at most 160 characters"),
        (
            "website",
            [
                "http://boats.example.com",
                "boats.example.com",
                "https://",
                'https://a b"><i>',
                "https://boats example.com",
                "https://boats.example.com/\nx",
                "https://boats.example.com/" + "x" * 300,
                ["https://boats.example.com"],
            ],
            "https address",
        ),
        ("githubLogin", ["carol boats", "x" * 40, "caf\u00e9", 7], "at most 39"),
    ],
)
def test_a_refused_field_is_named(world, field, values, says):
    for value in values:
        answer = _save(world, **{field: value})
        assert answer.status_code == 400, (value, answer.content)
        assert answer.json()["field"] == field, value
        assert says in answer.json()["error"]["message"]
    assert Publisher.objects.get(handle="c-test").website == ""


def test_what_is_right_is_saved(world):
    assert _save(world).status_code == 200
    row = Publisher.objects.get(handle="c-test")
    assert (row.website, row.github_login) == (GOOD["website"], GOOD["githubLogin"])
    empty = _save(world, website="", githubLogin="", bio="")
    assert empty.status_code == 200, empty.content
    assert Publisher.objects.get(handle="c-test").website == ""


def _declined(world) -> str | None:
    me = world.c.get("/omega-hub/v1/me").json()
    (mine,) = [p for p in me["publishers"] if p["handle"] == "c-test"]
    return mine["verificationDeclinedAt"]


def _ask(world) -> None:
    answer = world.c.post(
        f"{PROFILE}/verification-request", {"evidence": "See my site."}, format="json"
    )
    assert answer.status_code in (200, 201, 202), answer.content


def _decide(world, how) -> None:
    answer = world.b.post(f"{PUBLISHER}/{how}", {"note": "Looked at."}, format="json")
    assert answer.status_code == 200, answer.content


def test_the_settings_know_of_a_declined_request_until_the_next_one(world):
    assert _declined(world) is None
    _ask(world)
    assert _declined(world) is None
    _decide(world, "unverify")
    assert _declined(world)
    _ask(world)
    assert _declined(world) is None
    _decide(world, "verify")
    assert _declined(world) is None
    # Taking the badge away is another decision than declining a request.
    _decide(world, "unverify")
    assert _declined(world) is None
