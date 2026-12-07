"""Config projections for independently built API and web images."""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
# An explicit standard: the rollback value once Hydrogen is the default.
OVERRIDE = {"standard": "vertex_ai/gemini-3.7-flash"}
HYDROGEN = {"standard": "vertex_ai/gemini-4-hydrogen"}
LITE_ONLY = {"lite": "vertex_ai/gemini-3.5-flash-lite"}
IMAGE = os.environ.get("FRONTEND_IMAGE")


def test_web_image_packages_the_same_model_policy():
    backend = ROOT / "futureagi/agentic_eval/core/utils/platform-gemini.json"
    assert (ROOT / "frontend/platform-gemini.json").read_bytes() == backend.read_bytes()


@pytest.mark.parametrize("overrides", [{}, LITE_ONLY, OVERRIDE, HYDROGEN])
def test_bootstrap_projects_only_an_explicit_standard(tmp_path, overrides):
    result, path = _bootstrap(tmp_path, overrides)
    assert result.returncode == 0
    config = path.read_text()
    if "standard" in overrides:
        assert f'PLATFORM_GEMINI_STANDARD: "{overrides["standard"]}"' in config
    else:
        assert "PLATFORM_GEMINI_STANDARD" not in config
    assert "lite" not in config and "FI_PLATFORM_GEMINI_DEFAULTS" not in config


@pytest.mark.parametrize(
    "overrides",
    [
        {"standard": "not-a-hosted-model"},
        # Not a fully configured platform model, so not selectable.
        {"standard": "vertex_ai/gemini-3.8-flash"},
        {"lite": None},
        {**OVERRIDE, "lite": "not-a-lite-model"},
        {"typo": "not-public"},
    ],
)
def test_invalid_policy_is_rejected_before_writing_config(tmp_path, overrides):
    result, path = _bootstrap(tmp_path, overrides)
    assert result.returncode != 0 and not path.exists()


def _bootstrap(tmp_path, overrides):
    path = tmp_path / "config.js"
    (tmp_path / "platform-gemini.json").write_bytes(
        (ROOT / "frontend/platform-gemini.json").read_bytes()
    )
    result = subprocess.run(
        ["sh", str(ROOT / "frontend/docker-entrypoint.sh")],
        env={
            "PATH": os.environ.get("PATH", os.defpath),
            "FRONTEND_CONFIG_ONLY": "true",
            "CONFIG_PATH": str(path),
            "FI_PLATFORM_GEMINI_DEFAULTS": json.dumps(overrides),
        },
        check=False,
    )
    return result, path


@pytest.mark.skipif(not IMAGE, reason="needs a built FRONTEND_IMAGE")
@pytest.mark.parametrize(
    "overrides,read_only,expected_code,expected_output",
    [
        (OVERRIDE, False, 0, 'PLATFORM_GEMINI_STANDARD: "vertex_ai/gemini-3.7-flash"'),
        (OVERRIDE, True, 1, "a platform model override needs a writable config.js"),
        (LITE_ONLY, True, 0, "window.__FUTURE_AGI_CONFIG__ = {};"),
    ],
)
def test_image_bootstrap(overrides, read_only, expected_code, expected_output):
    # Keep the image's entrypoint and packaged policy. Read the file nginx would
    # serve; only /tmp (listener configuration) is writable in the fallback case.
    options = ["--read-only", "--tmpfs", "/tmp"] if read_only else []
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            *options,
            "-e",
            f"FI_PLATFORM_GEMINI_DEFAULTS={json.dumps(overrides)}",
            IMAGE,
            "cat",
            "/usr/share/nginx/html/config.js",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected_code, result.stderr
    assert expected_output in result.stdout + result.stderr
