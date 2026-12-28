"""What the page says about starting the downloaded files of a version."""

from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from rest_framework.test import APIClient

from omega_hub import official_seed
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


CHECKOUT = {
    "node": "22.18",
    "checkout": True,
    "packages": [],
    "chromium": False,
    "run": None,
}


@pytest.mark.parametrize(
    "code",
    [
        'import.meta.resolve("@omega/cli/x");',
        "import x from '@omega/cli';",
        'import "@omega/cli";',
        'export { x } from "@omega/cli/x";',
        'await import( /* later */ "@omega/cli");',
        "import {\n  x, // the first\n} from\n  '@omega/cli';",
        'const quote = /["\']/;\nimport x from "@omega/cli";',
    ],
)
def test_a_package_that_npm_does_not_have_needs_a_checkout(world, code):
    assert _with(world, {"more.mjs": f"{code}\n"}) == CHECKOUT


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("more.test.mjs", "import x from '@omega/cli';"),
        ("more.mjs", '// see import x from "@omega/cli"'),
        ("more.mjs", '/* import "@omega/cli" */'),
        ("more.mjs", "const example = `import x from '@omega/cli'`;"),
        ("more.mjs", 'print("@omega/cli");'),
    ],
)
def test_what_is_no_import_asks_for_nothing(world, path, code):
    start = _with(world, {path: f"{code}\n"})
    assert (start["checkout"], start["packages"]) == (False, [CORE])


FIELDS = [
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
]


@pytest.mark.parametrize("field", FIELDS)
def test_each_field_that_npm_reads_gets_both_names(world, field):
    """`npm install` in the folder fetches what package.json names, so a short name alone would bring a
    package that is not Omega's."""
    package = {"type": "module", field: {"@omega/memory": "*"}}
    start = _with(world, {"package.json": json.dumps(package)})
    memory = "@omega/memory@npm:@future-agi/omega-memory@^1"
    assert start["packages"] == [CORE, memory]


@pytest.mark.parametrize("field", FIELDS)
def test_a_name_that_npm_does_not_have_needs_a_checkout_in_each_field(world, field):
    package = {field: {"@omega/testing": "*"}}
    assert _with(world, {"package.json": json.dumps(package)}) == CHECKOUT


@pytest.mark.parametrize(
    "package",
    [
        json.dumps({"overrides": {"esbuild": "npm:is-odd@3.0.1"}}),
        json.dumps({"workspaces": ["more"]}),
        json.dumps({"resolutions": {"esbuild": "npm:is-odd@3.0.1"}}),
        json.dumps({"pnpm": {"overrides": {"esbuild": "npm:is-odd@3.0.1"}}}),
        json.dumps({"dependencies": ["@omega/core"]}),
        json.dumps({"devDependencies": "1"}),
        json.dumps({"devDependencies": None}),
        json.dumps({"peerDependencies": {"left-pad": "1.0.0"}}),
        json.dumps({"scripts": {"deploy": "node x.mjs"}}),
        json.dumps({"scripts": {"test": "x", "Test": "x"}}),
        json.dumps({"scripts": ["node x.mjs"]}),
        json.dumps({"bin": {"playwright": "x.mjs"}}),
        json.dumps({"devEngines": {"packageManager": {"name": "pnpm"}}}),
        json.dumps({"directories": {"bin": "tools"}}),
        "[]",
        "no json",
        "[" * 100_000,
    ],
)
def test_a_package_json_that_nobody_can_follow_gets_no_lines(world, package):
    """The version is published all the same, and its page opens."""
    assert _with(world, {"package.json": package}) is None


def test_scripts_from_the_short_list_change_nothing(world):
    package = json.dumps({"scripts": {"test": "node --test", "start": "node main.mjs"}})
    assert _with(world, {"package.json": package})["packages"] == [CORE]


@pytest.mark.parametrize("data", ["[]", "null", "7"])
def test_a_file_called_package_json_that_is_no_object_has_no_scripts(world, data):
    assert _with(world, {"samples/package.json": data})["packages"] == [CORE]


def test_the_checker_and_the_registry_have_the_same_lists():
    checker = Path(__file__).resolve().parents[3] / "services/omega-hub-checker/src"
    code = (checker / "deps.mjs").read_text()

    def names(constant: str) -> set[str]:
        line = next(x for x in code.splitlines() if x.startswith(f"const {constant} ="))
        return set(re.findall(r'"([^"]+)"', line))

    assert names("SCRIPTS") == starting.SCRIPTS
    assert names("SETTINGS") | names("LOCKFILES") == starting.SETTINGS
    assert names("STEERS") == set(starting.STEERS)


def test_the_command_lists_versions_that_ask_for_a_package_by_its_short_name(world):
    """Such a version keeps its lines on the page: they always say both names."""
    asked = {
        "dependencies": {"@omega/core": "^1"},
        "devDependencies": {"@omega/memory": "npm:@future-agi/omega-memory@^1"},
    }
    assert _with(world, {"package.json": json.dumps(asked)})["packages"] == [
        CORE,
        "@omega/memory@npm:@future-agi/omega-memory@^1",
    ]
    out = StringIO()
    call_command("omega_hub_other_scripts", stdout=out)
    assert out.getvalue().splitlines() == [
        "future-agi/first-agent@1.0.0  listed  package.json: @omega/core ^1",
        "1 version(s) looked at, 1 to look into",
    ]


def test_the_command_lists_versions_with_other_scripts(world):
    """What is on the Hub already stays there; a maintainer looks at it."""
    odd = json.dumps({"scripts": {"test": "x", "deploy": "x"}})
    _with(world, {"package.json": odd, ".pnpmfile.mjs": "export {}"})
    publish(world, "notes-plugin")
    out = StringIO()
    call_command("omega_hub_other_scripts", stdout=out)
    assert out.getvalue().splitlines() == [
        "future-agi/first-agent@1.0.0  listed  package.json: deploy, .pnpmfile.mjs",
        "2 version(s) looked at, 1 to look into",
    ]


@pytest.mark.parametrize(
    ("asked", "node"),
    [(">=22.13", "22.18"), (">=24", "24"), ("^23.4.1", "23.4"), ("lts", "22.18")],
)
def test_the_newer_node_counts(world, asked, node):
    assert _with(world, {}, requires={"node": asked})["node"] == node


def test_an_entry_that_opens_a_browser_says_so(world):
    assert _with(world, {}, requires={"playwright": True})["chromium"] is True


def test_the_command_is_quoted_for_a_shell(world):
    run = {"keyless": ["node", "main.mjs", "two words; ls"]}
    assert _with(world, {}, run=run)["run"] == "node main.mjs 'two words; ls'"


def test_a_page_never_reads_the_storage(world, monkeypatch):
    publish(world)

    def away(*args, **kwargs):
        raise ConnectionError("the storage is away")

    monkeypatch.setattr(storage, "read_bytes", away)
    assert _page("first-agent")["run"] == "node main.mjs"
    latest = (
        APIClient().get("/omega-hub/v1/entries/future-agi/first-agent").json()["latest"]
    )
    assert "start" not in latest["capabilities"]


def test_the_command_gives_older_versions_their_lines(world):
    publish(world, "first-agent")
    publish(world, "notes-plugin")
    lines = _page("first-agent")
    for version in Version.objects.all():
        version.capabilities = {"cli": True}
        version.save(update_fields=["capabilities"])
    assert _page("first-agent") is None
    lost = Version.objects.get(entry__name="notes-plugin")
    storage.get_store().delete(lost.bundle_key)

    def said(*options: str) -> list[str]:
        out = StringIO()
        call_command("omega_hub_start_lines", *options, stdout=out)
        return out.getvalue().splitlines()

    first = said()
    assert first[0].startswith(
        "future-agi/notes-plugin@1.0.0: its files cannot be read"
    )
    assert first[1:] == ["1 version(s) stored, 1 left"]
    assert _page("first-agent") == lines
    assert Version.objects.get(entry__name="first-agent").capabilities["cli"] is True
    assert said()[-1] == "0 version(s) stored, 1 left"
    assert said("--again")[-1] == "1 version(s) stored, 1 left"


def test_the_list_of_what_npm_has_is_compared_with_a_release(tmp_path):
    ours = official_seed.npm_packages()
    assert "core" in ours and "cli" not in ours
    assert official_seed.npm_difference(tmp_path) == []
    (tmp_path / "release").mkdir()
    file = tmp_path / "release" / "distribution.json"
    names = [f"@omega/{name}" for name in sorted(ours)]
    file.write_text(json.dumps({"ship": {"cli": "@omega/cli", "libraries": names}}))
    assert official_seed.npm_difference(tmp_path) == []
    names[0] = "@omega/new-one"
    file.write_text(json.dumps({"ship": {"cli": "@omega/cli", "libraries": names}}))
    assert official_seed.npm_difference(tmp_path) == ["agent-harness", "new-one"]
