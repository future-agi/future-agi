"""What the page says about starting the downloaded files of a version."""

from __future__ import annotations

import json

import pytest
from rest_framework.test import APIClient

from omega_hub.models import Version
from omega_hub.services import starting, storage
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import entry_files

pytestmark = pytest.mark.django_db

CORE = "@omega/core@npm:@future-agi/omega-core@^1"


def _page(name: str) -> dict | None:
    answer = APIClient().get(f"/omega-hub/v1/entries/future-agi/{name}")
    assert answer.status_code == 200, answer.content
    return answer.json()["latest"]["start"]


@pytest.mark.parametrize(
    ("name", "packages", "run"),
    [
        ("first-agent", [CORE], "node main.mjs"),
        ("engineering-team", [CORE, "tsx"], "node --import tsx main.ts"),
        ("notes-plugin", ["tsx"], "node --import tsx main.ts"),
    ],
)
def test_the_page_names_the_packages_and_the_command(world, name, packages, run):
    publish(world, name)
    assert _page(name) == {
        "node": "22.18",
        "checkout": False,
        "packages": packages,
        "chromium": False,
        "run": run,
    }


def _with(world, extra: dict[str, str], **manifest) -> dict | None:
    more = {path: text.encode() for path, text in extra.items()}
    publish(
        world, files=entry_files("first-agent", manifest=manifest or None, extra=more)
    )
    return _page("first-agent")


def test_a_package_that_npm_does_not_have_needs_a_checkout(world):
    start = _with(world, {"more.mjs": 'import.meta.resolve("@omega/cli/x");\n'})
    assert (start["checkout"], start["packages"], start["run"]) == (True, [], None)


def test_a_test_file_asks_for_nothing(world):
    start = _with(world, {"more.test.mjs": "import x from '@omega/cli';\n"})
    assert start["packages"] == [CORE]


def test_what_package_json_asks_for_gets_both_names(world):
    package = {"dependencies": {"@omega/memory": "^1.0.0"}}
    start = _with(world, {"package.json": json.dumps(package)})
    memory = "@omega/memory@npm:@future-agi/omega-memory@^1"
    assert start["packages"] == [CORE, memory]


def test_an_entry_that_opens_a_browser_says_so(world):
    assert _with(world, {}, requires={"playwright": True})["chromium"] is True


def test_the_command_is_quoted_for_a_shell(world):
    run = {"keyless": ["node", "main.mjs", "two words; ls"]}
    assert _with(world, {}, run=run)["run"] == "node main.mjs 'two words; ls'"


def test_the_page_opens_while_the_files_cannot_be_read(world):
    publish(world)
    version = Version.objects.get()
    storage.get_store().delete(version.bundle_key)
    assert _page("first-agent") is None
    assert starting.how_to_start(version) is None
