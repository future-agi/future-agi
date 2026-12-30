"""The connector sign-in modules import each other; any of them can load first."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
PROBE = """\
import sys
from importlib import import_module

import django

django.setup()
first = sys.argv[1]
assert first not in sys.modules, f"django.setup() already loads {first}"
import_module(first)
"""


@pytest.mark.unit
@pytest.mark.parametrize(
    "first",
    [
        "agentcc.services.connector_k2",
        "agentcc.services.mcp_connections",
        "agentcc.services.mcp_upstream_oauth",
        "agentcc.services.connector_catalog_oauth",
        "agentcc.services.connector_org_app_oauth",
    ],
)
def test_a_sign_in_module_loads_first(first):
    loaded = subprocess.run(
        [sys.executable, "-c", PROBE, first],
        cwd=BACKEND,
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tfc.settings.test"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert loaded.returncode == 0, loaded.stderr
