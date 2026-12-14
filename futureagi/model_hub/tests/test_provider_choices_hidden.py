"""PaLM stays in the provider enum but is not offered to users.

Pure unit test: rebuilds LiteLlmModelProvider and its helpers from the source of
choices.py so it runs without Django, a database or the heavy module imports.
"""

import ast
from enum import Enum
from pathlib import Path

CHOICES_PATH = Path(__file__).resolve().parents[1] / "models" / "choices.py"
NEEDED = {"LiteLlmModelProvider", "ProviderLogoUrls"}
NEEDED_ASSIGNS = {"_PROVIDER_DISPLAY_NAMES", "_HIDDEN_PROVIDERS"}


def _load():
    tree = ast.parse(CHOICES_PATH.read_text())
    nodes = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name in NEEDED:
            nodes.append(node)
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in NEEDED_ASSIGNS for t in node.targets
        ):
            nodes.append(node)
    module = ast.Module(body=nodes, type_ignores=[])
    ns = {"Enum": Enum}
    exec(compile(module, str(CHOICES_PATH), "exec"), ns)
    return ns


def test_palm_enum_value_is_kept():
    ns = _load()
    assert ns["LiteLlmModelProvider"].PALM.value == "palm"
    assert "PALM" in ns["ProviderLogoUrls"].__members__


def test_get_choices_hides_palm():
    ns = _load()
    values = [value for value, _label in ns["LiteLlmModelProvider"].get_choices()]
    assert "palm" not in values
    labels = [label.lower() for _value, label in ns["LiteLlmModelProvider"].get_choices()]
    assert "palm" not in labels


def test_get_choices_keeps_other_providers():
    ns = _load()
    values = {value for value, _label in ns["LiteLlmModelProvider"].get_choices()}
    for provider in ("openai", "anthropic", "vertex_ai", "gemini"):
        assert provider in values
    assert len(values) == len(ns["LiteLlmModelProvider"]) - 1
