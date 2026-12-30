"""scripts/omega-hub/lane-env.sh, which dev-up.sh and hub-manage.sh source: its defaults must pass the
local gate of the seed and dev-approve commands, or the dev stack stops at the seed."""

import subprocess
from pathlib import Path

import pytest

from omega_hub import conf

LANE_ENV = Path(__file__).resolve().parents[3] / "scripts" / "omega-hub" / "lane-env.sh"


@pytest.fixture(autouse=True)
def _require_lane_env_script():
    if not LANE_ENV.exists():
        pytest.skip("scripts/omega-hub/lane-env.sh not present in this slice")


def _lane_env(**env):
    out = subprocess.run(
        ["sh", "-c", f'. "{LANE_ENV}"; echo "$ENV_TYPE $DEBUG"'],
        env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    env_type, _, debug = out.strip().partition(" ")
    return env_type, debug.lower() == "true"


def test_lane_defaults_pass_the_local_gate(settings):
    env_type, debug = _lane_env()
    settings.ENV_TYPE, settings.DEBUG, settings.TESTING = env_type, debug, False
    assert conf.is_local_dev()


def test_the_callers_environment_wins():
    assert _lane_env(ENV_TYPE="test", DEBUG="false") == ("test", False)
