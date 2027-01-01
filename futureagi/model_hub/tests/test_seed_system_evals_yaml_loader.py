"""The eval definitions parse the same with libyaml as with yaml.safe_load."""

import runpy

import pytest
import yaml

from model_hub.management.commands import seed_system_evals as seeder

FUNCTION_EVAL = """\
eval_id: 1
name: word_count
visible_ui: yes
config:
  threshold: 0.5
  code: |
    def evaluate(**kwargs):
        return 1.0
"""
AGENT_EVAL = """\
eval_id: 2
name: "tone \\u2013 café"
eval_tags: [Voice, Conversation]
"""


def test_every_shipped_definition_parses_as_safe_load_does():
    paths = sorted(seeder.SYSTEM_EVALS_DIR.glob("*/*.yaml"))
    assert paths

    different = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        parsed = yaml.load(text, Loader=seeder._YAML_SAFE_LOADER)
        # repr also tells 1 from True and 1.0, and keeps the key order.
        if repr(parsed) != repr(yaml.safe_load(text)):
            different.append(path.name)
    assert different == []


@pytest.mark.parametrize("loader", [seeder._YAML_SAFE_LOADER, yaml.SafeLoader])
def test_load_yaml_evals_returns_the_same_with_either_loader(
    monkeypatch, tmp_path, loader
):
    (tmp_path / "function").mkdir()
    (tmp_path / "agent").mkdir()
    (tmp_path / "function" / "a.yaml").write_text(FUNCTION_EVAL, encoding="utf-8")
    (tmp_path / "function" / "broken.yaml").write_text("name: [", encoding="utf-8")
    (tmp_path / "function" / "empty.yaml").write_text("", encoding="utf-8")
    (tmp_path / "agent" / "b.yaml").write_text(AGENT_EVAL, encoding="utf-8")
    monkeypatch.setattr(seeder, "SYSTEM_EVALS_DIR", tmp_path)
    monkeypatch.setattr(seeder, "_YAML_SAFE_LOADER", loader)

    assert seeder.load_yaml_evals() == [
        {
            **yaml.safe_load(FUNCTION_EVAL),
            "_source_file": "function/a.yaml",
            "_track": "function",
        },
        {
            **yaml.safe_load(AGENT_EVAL),
            "_source_file": "agent/b.yaml",
            "_track": "agent",
        },
    ]


def test_the_loader_refuses_python_object_tags():
    with pytest.raises(yaml.constructor.ConstructorError):
        yaml.load("!!python/object/apply:os.getcwd []", Loader=seeder._YAML_SAFE_LOADER)


def test_libyaml_is_used_when_pyyaml_has_it():
    expected = yaml.CSafeLoader if yaml.__with_libyaml__ else yaml.SafeLoader
    assert seeder._YAML_SAFE_LOADER is expected


def test_the_python_loader_is_used_without_libyaml(monkeypatch):
    monkeypatch.delattr(yaml, "CSafeLoader", raising=False)
    # A separate copy of the module, so the imported one keeps its loader.
    module = runpy.run_path(seeder.__file__)
    assert module["_YAML_SAFE_LOADER"] is yaml.SafeLoader
