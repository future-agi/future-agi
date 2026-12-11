import importlib.util
import os
import re
from unittest import mock

import pytest

# Test parse_extra_safe_modules and deny-list without requiring full Django boot
_SANDBOX_PATH = os.path.join(
    os.path.dirname(__file__), "..", "fi_utils", "sandbox.py"
)


def _load_sandbox_helpers():
    """Load parse_extra_safe_modules and _DENIED_EXTRA_MODULE_ROOTS."""
    import ast

    with open(_SANDBOX_PATH, encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    ns = {
        "os": os,
        "re": re,
        "logger": mock.MagicMock(),
    }
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in (
                    "_EXTRA_MODULE_NAME_RE",
                    "_DENIED_EXTRA_MODULE_ROOTS",
                ):
                    exec(compile(ast.Module([node], []), _SANDBOX_PATH, "exec"), ns)
        elif isinstance(node, ast.FunctionDef) and node.name == "parse_extra_safe_modules":
            exec(compile(ast.Module([node], []), _SANDBOX_PATH, "exec"), ns)
    return ns


_HELPERS = _load_sandbox_helpers()
parse_extra_safe_modules = _HELPERS["parse_extra_safe_modules"]
DENIED_ROOTS = _HELPERS["_DENIED_EXTRA_MODULE_ROOTS"]


def test_parse_empty_or_none():
    assert parse_extra_safe_modules(None) == ()
    assert parse_extra_safe_modules("") == ()
    assert parse_extra_safe_modules("   ,  ") == ()


def test_parse_valid_modules_and_logs_warning():
    _HELPERS["logger"].warning.reset_mock()
    res = parse_extra_safe_modules("yaml, bs4.builder, yaml")
    assert res == ("yaml", "bs4.builder")
    _HELPERS["logger"].warning.assert_called_once()


@pytest.mark.parametrize(
    "bad_name",
    ["_private", ".leading_dot", "mod.*", "123numeric", "a..b", "a-b", "foo bar"],
)
def test_parse_rejects_invalid_module_names(bad_name):
    with pytest.raises(ValueError, match="Invalid module name"):
        parse_extra_safe_modules(bad_name)


def test_every_denied_root_and_dotted_child_is_refused():
    for root in DENIED_ROOTS:
        with pytest.raises(ValueError, match="deny-list"):
            parse_extra_safe_modules(root)
        with pytest.raises(ValueError, match="deny-list"):
            parse_extra_safe_modules(f"{root}.submodule")


def test_cloud_deployment_mode_refuses_extra_modules(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_MODE", "cloud")
    with pytest.raises(ValueError, match="self-hosted"):
        parse_extra_safe_modules("yaml")
