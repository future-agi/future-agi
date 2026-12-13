"""The standalone update probe on this checkout's own tfc/settings/settings.py.

The probe reads INSTALLED_APPS as data, never as code: these tests run it on
the real settings file, with the app mapping it ships with.
"""

import ast
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND = (REPO_ROOT / "futureagi").resolve()


def _probe():
    spec = importlib.util.spec_from_file_location(
        "standalone_probe_settings_fixture",
        REPO_ROOT / "deploy/update/probes/standalone.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mapping():
    """The reviewed app mapping the probe ships with."""
    return json.loads((REPO_ROOT / "deploy/update/migration-apps.json").read_bytes())


def _listed_apps(probe):
    """INSTALLED_APPS as written, read as the probe reads it: data, not code."""
    tree = ast.parse((BACKEND / "tfc/settings/settings.py").read_bytes())
    (assignment,) = [
        node for node in tree.body if probe._assigned_name(node, "INSTALLED_APPS")
    ]
    return ast.literal_eval(assignment.value)


def test_the_stock_admin_app_is_listed_and_tfc_once():
    probe = _probe()
    by_module = {row["module"]: row for row in _mapping()["apps"]}
    entries = {}
    for value in _listed_apps(probe):
        module = probe._app_module(value, by_module)
        entries.setdefault(module, []).append(value)
    # No "<module>.apps.<Class>" entry stands in for django.contrib.admin.
    assert entries["django.contrib.admin"] == ["django.contrib.admin"]
    assert entries["tfc"] == ["tfc.apps.TfcConfig"]


def test_active_apps_accepts_the_real_settings():
    probe = _probe()
    mapping = _mapping()
    # Library apps are empty stand-in directories: the probe reads only
    # their presence and the label their module path implies.
    with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ):
        os.environ.pop("EE_LICENSE_KEY", None)
        os.environ.pop("CLOUD_DEPLOYMENT", None)
        library = Path(temp).resolve()
        for row in mapping["apps"]:
            if row["location"] == "python_purelib":
                (library / row["source_root"]).mkdir(parents=True)
        active = probe.active_apps(mapping, BACKEND, library)
    modules = [row["module"] for row, _root in active]
    assert "django.contrib.admin" in modules
    assert modules.count("tfc") == 1
