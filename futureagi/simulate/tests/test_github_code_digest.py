from unittest.mock import patch

import pytest

from simulate.services import github_code_digest as digest
from simulate.services.harness_github import ReadCredential

BASE = "/repos/acme/agent"
COMMIT = "a" * 40
ROOT = "1" * 40
CODE = "2" * 40
CREDENTIAL = ReadCredential(anonymous_public=True)


def _tree(*entries):
    return {
        "tree": [
            {"path": path, "type": kind, "mode": "100644", "sha": sha}
            for path, kind, sha in entries
        ]
    }


def _github(trees):
    def body(path, credential):
        if path == f"{BASE}/git/commits/{COMMIT}":
            return {"tree": {"sha": ROOT}}
        key = path.rsplit("/", 1)[-1]
        return trees.get(key)

    return body


def _digest(trees, subfolder=""):
    with patch.object(digest, "_body", side_effect=_github(trees)):
        return digest._digest_of(BASE, COMMIT, subfolder, CREDENTIAL)


def _root(readme="r1", code="c1"):
    return {
        ROOT: _tree(
            ("README.md", "blob", readme),
            ("app.py", "blob", code),
            ("docs", "tree", "d1"),
        )
    }


def test_a_readme_only_change_keeps_the_digest():
    assert _digest(_root(readme="r1")) == _digest(_root(readme="r2"))


def test_a_code_change_changes_the_digest():
    assert _digest(_root(code="c1")) != _digest(_root(code="c2"))


def test_a_docs_folder_change_keeps_the_digest():
    changed = _root()
    changed[ROOT]["tree"][2]["sha"] = "d2"

    assert _digest(_root()) == _digest(changed)


def test_a_subfolder_digest_ignores_changes_outside_it():
    def trees(outside):
        return {
            ROOT: _tree(("other.py", "blob", outside), ("agent", "tree", CODE)),
            CODE: _tree(("main.py", "blob", "m1")),
        }

    assert _digest(trees("o1"), "agent") == _digest(trees("o2"), "agent")


def test_a_subfolder_that_is_missing_has_no_digest():
    trees = {ROOT: _tree(("app.py", "blob", "c1"))}

    assert _digest(trees, "agent") is None


def test_a_throttled_read_has_no_digest():
    assert _digest({}) is None


def test_a_truncated_listing_has_no_digest():
    trees = {ROOT: {**_tree(("app.py", "blob", "c1")), "truncated": True}}

    assert _digest(trees) is None


def test_a_listing_of_only_docs_has_no_digest():
    trees = {ROOT: _tree(("README.md", "blob", "r1"))}

    assert _digest(trees) is None


def test_code_digest_never_raises_when_the_read_fails():
    with patch.object(digest, "_digest_of", side_effect=RuntimeError("boom")):
        found = digest.code_digest(
            organization_id=None,
            workspace_id=None,
            source={"repository": "acme/agent"},
            commit_sha=COMMIT,
        )

    assert found is None


@pytest.mark.parametrize(
    "name",
    [
        "README",
        "README.md",
        "readme.md",
        "README.rst",
        "LICENSE",
        "LICENSE.txt",
        "LICENCE",
        "COPYING",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "NOTICE",
    ],
)
def test_documentation_files_are_recognised_by_their_exact_name(name):
    assert digest._is_docs(name, "blob") is True


@pytest.mark.parametrize(
    "name",
    [
        "licensed_tools.py",
        "changelog_parser.py",
        "notice_handler.py",
        "readme_loader.py",
        "copying_utils.py",
        "system_prompt.md",
        "AGENTS.md",
        "instructions.md",
        "prompts.rst",
        "README.py",
        "app.py",
    ],
)
def test_code_and_prompt_files_are_never_taken_for_documentation(name):
    assert digest._is_docs(name, "blob") is False


@pytest.mark.parametrize(
    ("name", "kind", "expected"),
    [
        ("docs", "tree", True),
        ("Doc", "tree", True),
        ("docs", "blob", False),
        ("docs_tools", "tree", False),
        ("agent", "tree", False),
    ],
)
def test_only_the_docs_folders_count_as_documentation_folders(name, kind, expected):
    assert digest._is_docs(name, kind) is expected


def _with(name, sha):
    changed = _root()
    changed[ROOT]["tree"].append(
        {"path": name, "type": "blob", "mode": "100644", "sha": sha}
    )
    return changed


@pytest.mark.parametrize("name", ["system_prompt.md", "AGENTS.md", "licensed_tools.py"])
def test_a_change_to_a_prompt_or_look_alike_file_changes_the_digest(name):
    assert _digest(_with(name, "p1")) != _digest(_with(name, "p2"))


def test_a_change_to_a_license_file_keeps_the_digest():
    assert _digest(_with("LICENSE", "l1")) == _digest(_with("LICENSE", "l2"))
