"""Upgrade persisted retrieval templates without changing the rest of the catalog."""

import builtins
from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from django.core.cache import cache

from agentic_eval.core_evals.fi_evals.function.functions import custom_code_eval
from agentic_eval.core_evals.fi_utils import sandbox
from model_hub.management.commands import seed_system_evals as seeder
from model_hub.models.evals_metric import EvalTemplate

# Exact public-dev 344845831f944b7f388b24ebb07924222bf13a21 template.
PREVIOUS_VERSION = 32
PREVIOUS_MAP = (
    Path(__file__).parent / "fixtures/map_version_32/mean_average_precision.yaml"
)
# Last version before MAP took k and context precision took noise_score.
PREVIOUS_RETRIEVAL_VERSION = 41
RETRIEVAL_PARAM_IDS = {187, 192}


def _rows():
    return {
        row["eval_id"]: row
        for row in EvalTemplate.no_workspace_objects.filter(owner="system").values()
    }


def _raw_score(code, hypothesis, reference):
    namespace: dict = {}
    vars(builtins)["exec"](compile(code, "stored-map", "exec"), namespace)
    return namespace["evaluate"](None, hypothesis, reference, None)["score"]


def test_catalog_version_advances_past_previous_map_install():
    assert seeder.SYSTEM_EVALS_VERSION > PREVIOUS_VERSION


@pytest.mark.django_db
def test_map_upgrade_preserves_catalog_and_repeat_seed_is_idempotent(
    monkeypatch,
):
    previous_cache = cache.get("system_evals_version")
    definitions = seeder.load_yaml_evals()
    old_definitions = deepcopy(definitions)
    for index, definition in enumerate(old_definitions):
        if definition["eval_id"] == 187:
            old_definitions[index] = {
                **yaml.safe_load(PREVIOUS_MAP.read_text()),
                "_track": definition["_track"],
                "_source_file": definition["_source_file"],
            }
    import json as _json
    import subprocess as _subprocess
    import sys as _sys
    import tempfile as _tempfile

    class _Resp:
        def __init__(self, body: bytes):
            self._body = body

        def read(self, amt: int = -1) -> bytes:
            return self._body if amt < 0 else self._body[:amt]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        payload = _json.loads(req.data)
        script = sandbox._build_python_sandbox_script(
            payload["code"], payload.get("input_data") or {}
        )
        with _tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(script)
            script_path = f.name
        try:
            proc = _subprocess.run(
                [_sys.executable, "-I", script_path],
                capture_output=True,
                text=True,
                timeout=15,
                cwd="/tmp",
            )
            return _Resp(proc.stdout.strip().encode())
        finally:
            Path(script_path).unlink(missing_ok=True)

    monkeypatch.setattr(sandbox, "CODE_EXECUTOR_URL", "http://code-executor.test:8060")
    monkeypatch.setattr(sandbox.urllib.request, "urlopen", fake_urlopen)
    try:
        with monkeypatch.context() as old_install:
            old_install.setattr(seeder, "SYSTEM_EVALS_VERSION", PREVIOUS_VERSION)
            old_install.setattr(seeder, "load_yaml_evals", lambda: old_definitions)
            seeder.seed_evals(force=True)
        assert cache.get("system_evals_version") == PREVIOUS_VERSION
        before = _rows()
        old_code = before[187]["config"]["code"]
        assert _raw_score(old_code, ["a", "a"], ["a"]) == 2.0
        # Preserve the actual runtime failure separately from the raw score:
        # the old local helper name is rejected by the production compiler.
        with pytest.raises(ValueError, match='"_p" is an invalid variable name'):
            custom_code_eval(old_code, hypothesis=["a", "a", "b"], reference=["a", "b"])

        assert seeder.seed_evals() == (0, 1, len(definitions) - 1)
        after = _rows()
        assert set(after) == set(before)
        assert {key: value for key, value in before.items() if key != 187} == {
            key: value for key, value in after.items() if key != 187
        }
        assert after[187]["id"] == before[187]["id"]
        assert after[187]["config"] == next(
            seeder._yaml_to_template_fields(item)["config"]
            for item in definitions
            if item["eval_id"] == 187
        )
        assert cache.get("system_evals_version") == seeder.SYSTEM_EVALS_VERSION
        new_code = after[187]["config"]["code"]
        assert _raw_score(new_code, ["a", "a"], ["a"]) == 1.0
        for hypothesis, reference, expected in [
            (["a", "a", "b"], ["a", "b"], 5 / 6),
            (["a", "b"], ["a", "b"], 1.0),
            (["a", "x", "b"], ["a", "b"], 5 / 6),
            (["x"], ["a"], 0.0),
            (["a"], [], 0.0),
        ]:
            assert custom_code_eval(
                new_code, hypothesis=hypothesis, reference=reference
            )["result"] == pytest.approx(expected)
        assert seeder.seed_evals() == (0, 0, 0)
        assert _rows() == after
        assert seeder.seed_evals(force=True) == (0, 0, len(definitions))
        assert _rows() == after
    finally:
        if previous_cache is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous_cache, timeout=None)


def test_catalog_version_advances_past_previous_retrieval_install():
    assert seeder.SYSTEM_EVALS_VERSION > PREVIOUS_RETRIEVAL_VERSION


def _strip_optional_params(definition):
    # Derived from the current YAML, not an exact copy of the previous template:
    # only the optional-parameter keys are removed from the stored config.
    config = definition["config"]
    config.pop("function_params_schema")
    config.pop("optional_keys", None)
    for key in ("k", "noise_score", "response", "reference_answer"):
        config["config_params_desc"].pop(key, None)


def _other_rows(rows):
    return {key: row for key, row in rows.items() if key not in RETRIEVAL_PARAM_IDS}


@pytest.mark.django_db
def test_retrieval_params_reach_an_installed_catalog(monkeypatch):
    previous_cache = cache.get("system_evals_version")
    definitions = seeder.load_yaml_evals()
    old_definitions = deepcopy(definitions)
    for definition in old_definitions:
        if definition["eval_id"] in RETRIEVAL_PARAM_IDS:
            _strip_optional_params(definition)
    try:
        with monkeypatch.context() as old_install:
            old_install.setattr(
                seeder, "SYSTEM_EVALS_VERSION", PREVIOUS_RETRIEVAL_VERSION
            )
            old_install.setattr(seeder, "load_yaml_evals", lambda: old_definitions)
            seeder.seed_evals(force=True)
        assert cache.get("system_evals_version") == PREVIOUS_RETRIEVAL_VERSION
        before = _rows()
        for eval_id in RETRIEVAL_PARAM_IDS:
            assert "function_params_schema" not in before[eval_id]["config"]

        # Without a version bump the seeder stops here and returns (0, 0, 0).
        changed = len(RETRIEVAL_PARAM_IDS)
        assert seeder.seed_evals() == (0, changed, len(definitions) - changed)
        after = _rows()
        assert set(after) == set(before)
        assert _other_rows(after) == _other_rows(before)
        current = {
            item["eval_id"]: seeder._yaml_to_template_fields(item)["config"]
            for item in definitions
        }
        for eval_id in RETRIEVAL_PARAM_IDS:
            assert after[eval_id]["id"] == before[eval_id]["id"]
            assert after[eval_id]["config"] == current[eval_id]
        map_schema = after[187]["config"]["function_params_schema"]
        assert map_schema["k"]["default"] is None
        ctx_config = after[192]["config"]
        assert ctx_config["function_params_schema"]["noise_score"]["default"] is None
        assert ctx_config["optional_keys"] == ["response", "reference_answer"]
        assert cache.get("system_evals_version") == seeder.SYSTEM_EVALS_VERSION
    finally:
        if previous_cache is None:
            cache.delete("system_evals_version")
        else:
            cache.set("system_evals_version", previous_cache, timeout=None)
