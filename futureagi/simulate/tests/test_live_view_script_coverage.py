"""Completeness guard ensuring ZERO fake-guest YAML scripts lack a dedicated integration module."""

from __future__ import annotations

import importlib
from pathlib import Path

from simulate.testing.fake_guest import SCRIPTS_DIR, list_scripts

TESTS_DIR = Path(__file__).resolve().parent


def test_every_fake_guest_yaml_script_has_dedicated_live_view_integration_module():
    yaml_stems = sorted(path.stem for path in SCRIPTS_DIR.glob("*.yaml"))
    discovered = list_scripts()
    assert yaml_stems == discovered
    assert len(yaml_stems) > 0

    missing_modules: list[str] = []
    for script_name in yaml_stems:
        module_path = TESTS_DIR / f"test_live_view_{script_name}.py"
        if not module_path.is_file():
            missing_modules.append(script_name)
            continue
        module = importlib.import_module(f"simulate.tests.test_live_view_{script_name}")
        assert getattr(module, "COVERED_SCRIPT", None) == script_name
        test_functions = [
            name
            for name in dir(module)
            if name.startswith("test_") and callable(getattr(module, name))
        ]
        assert test_functions, f"{module_path.name} defines no test_* functions"

    assert missing_modules == [], (
        f"Uncovered fake-guest YAML scripts without integration test modules: {missing_modules}"
    )
