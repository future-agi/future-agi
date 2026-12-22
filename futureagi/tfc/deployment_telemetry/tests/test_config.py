import json
from pathlib import Path
from unittest.mock import patch

import pytest

from tfc.deployment_telemetry import config as config_module
from tfc.deployment_telemetry.config import (
    detect_deployment_type,
    get_event_flush_seconds,
    get_telemetry_interval_hours,
    get_telemetry_jitter_seconds,
    get_telemetry_url,
    get_version,
    is_self_hosted_deployment,
    telemetry_is_disabled,
)


@pytest.mark.parametrize(
    ("do_not_track", "analytics", "legacy", "expected"),
    [
        (None, None, None, True),
        ("1", None, None, True),
        ("true", None, None, True),
        ("false", "on", None, True),
        ("0", None, None, True),
        (" 0 ", "true", None, False),
        ("", None, None, True),
        (None, "off", None, True),
        (None, "0", None, True),
        (None, "false", None, True),
        (None, "no", None, True),
        (None, "garbage", None, True),
        (None, "on", None, False),
        (None, "1", None, False),
        (None, "true", None, False),
        (None, " YES ", None, False),
        (None, "", None, True),
        (None, "on", "true", True),
        (None, None, "1", True),
        (None, None, " TRUE ", True),
        (None, None, "yes", True),
        (None, None, "on", True),
        (None, None, "false", True),
    ],
)
def test_telemetry_is_disabled(monkeypatch, do_not_track, analytics, legacy, expected):
    for name, value in (
        ("DO_NOT_TRACK", do_not_track),
        ("FUTURE_AGI_ANALYTICS", analytics),
        ("FUTURE_AGI_TELEMETRY_DISABLED", legacy),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    assert telemetry_is_disabled() is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "https://api.futureagi.com"),
        ("", "https://api.futureagi.com"),
        ("   ", "https://api.futureagi.com"),
        ("https://example.com/", "https://example.com"),
        ("https://example.com", "https://example.com"),
    ],
)
def test_telemetry_url_empty_means_unset(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("FUTURE_AGI_TELEMETRY_URL", raising=False)
    else:
        monkeypatch.setenv("FUTURE_AGI_TELEMETRY_URL", raw)
    assert get_telemetry_url() == expected


@pytest.mark.parametrize("interval", [1, 2, 3, 4, 6, 8, 12, 24])
def test_valid_intervals(monkeypatch, interval):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_INTERVAL_HOURS", str(interval))
    assert get_telemetry_interval_hours() == interval


@pytest.mark.parametrize("interval", ["bad", "0", "5", "7", "10", "25"])
def test_invalid_intervals_fall_back_to_six(monkeypatch, interval):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_INTERVAL_HOURS", interval)
    assert get_telemetry_interval_hours() == 6


def test_default_jitter_is_thirty_minutes(monkeypatch):
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_JITTER_SECONDS", raising=False)
    assert get_telemetry_jitter_seconds() == 1800


@pytest.mark.parametrize("value", ["0", "45", "1800"])
def test_valid_jitter(monkeypatch, value):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_JITTER_SECONDS", value)
    assert get_telemetry_jitter_seconds() == int(value)


@pytest.mark.parametrize("value", ["bad", "-1"])
def test_invalid_jitter_falls_back_to_thirty_minutes(monkeypatch, value):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_JITTER_SECONDS", value)
    assert get_telemetry_jitter_seconds() == 1800


@pytest.mark.parametrize("value", ["30", "60", "900"])
def test_valid_event_flush_interval(monkeypatch, value):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_EVENT_FLUSH_SECONDS", value)
    assert get_event_flush_seconds() == int(value)


@pytest.mark.parametrize("value", ["bad", "0", "29", "901"])
def test_invalid_event_flush_interval_falls_back_to_one_minute(monkeypatch, value):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_EVENT_FLUSH_SECONDS", value)
    assert get_event_flush_seconds() == 60


def test_version_fallback_chain(monkeypatch):
    monkeypatch.delenv("FUTURE_AGI_VERSION", raising=False)
    monkeypatch.delenv("SERVICE_VERSION", raising=False)
    monkeypatch.setenv("GIT_SHA", "git-version")
    assert get_version() == "git-version"

    monkeypatch.setenv("SERVICE_VERSION", "service-version")
    assert get_version() == "service-version"

    monkeypatch.setenv("FUTURE_AGI_VERSION", "release-version")
    assert get_version() == "release-version"


@pytest.mark.parametrize("placeholder", ["unknown", "latest", "", "  "])
def test_version_placeholders_do_not_hide_a_baked_version(monkeypatch, placeholder):
    """Compose passes FUTURE_AGI_VERSION=unknown (and the image tag defaults
    to latest) when .env leaves it blank; a version baked into the image must
    still be reported."""
    monkeypatch.setenv("FUTURE_AGI_VERSION", placeholder)
    monkeypatch.setenv("SERVICE_VERSION", "1.8.0")
    monkeypatch.delenv("GIT_SHA", raising=False)
    assert get_version() == "1.8.0"


def test_version_keeps_a_placeholder_when_nothing_better_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(config_module, "_SOURCE_CHECKOUT_ROOT", tmp_path)
    monkeypatch.setenv("FUTURE_AGI_VERSION", "latest")
    monkeypatch.delenv("SERVICE_VERSION", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)
    assert get_version() == "latest"

    monkeypatch.delenv("FUTURE_AGI_VERSION")
    assert get_version() == "unknown"


def _clear_version_env(monkeypatch):
    for name in ("FUTURE_AGI_VERSION", "SERVICE_VERSION", "GIT_SHA"):
        monkeypatch.delenv(name, raising=False)


def _use_checkout(monkeypatch, root, manifest, *, git="dir"):
    """Point the lookup at ``root`` laid out as a checkout: ``.git`` (a
    directory, or a file as in a git worktree) and the release manifest."""
    if git == "dir":
        (root / ".git").mkdir()
    elif git == "file":
        (root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    path = root / ".release-please-manifest.json"
    if isinstance(manifest, bytes):
        path.write_bytes(manifest)
    elif manifest is not None:
        path.write_text(manifest, encoding="utf-8")
    monkeypatch.setattr(config_module, "_SOURCE_CHECKOUT_ROOT", root)
    return path


@pytest.mark.parametrize("git", ["dir", "file"])
def test_source_checkout_reports_its_release_as_a_source_build(
    monkeypatch, tmp_path, git
):
    """A bare-metal install runs from a checkout and sets no version
    variable; it reports the release the checkout contains, marked +source
    so it never counts as that release's published image."""
    _clear_version_env(monkeypatch)
    _use_checkout(monkeypatch, tmp_path, '{\n  ".": "1.63.0"\n}\n', git=git)
    assert get_version() == "v1.63.0+source"


@pytest.mark.parametrize("placeholder", ["unknown", "latest", "", "  "])
def test_source_checkout_beats_a_placeholder(monkeypatch, tmp_path, placeholder):
    _clear_version_env(monkeypatch)
    monkeypatch.setenv("FUTURE_AGI_VERSION", placeholder)
    _use_checkout(monkeypatch, tmp_path, '{".": "1.63.0"}')
    assert get_version() == "v1.63.0+source"


@pytest.mark.parametrize("name", ["FUTURE_AGI_VERSION", "SERVICE_VERSION", "GIT_SHA"])
def test_a_real_version_variable_beats_the_source_checkout(monkeypatch, tmp_path, name):
    _clear_version_env(monkeypatch)
    monkeypatch.setenv(name, "v1.59.1")
    _use_checkout(monkeypatch, tmp_path, '{".": "1.63.0"}')
    assert get_version() == "v1.59.1"


def test_a_manifest_without_git_is_not_a_checkout(monkeypatch, tmp_path):
    _clear_version_env(monkeypatch)
    _use_checkout(monkeypatch, tmp_path, '{".": "1.63.0"}', git=None)
    assert get_version() == "unknown"


def test_git_without_a_manifest_reports_unknown(monkeypatch, tmp_path):
    _clear_version_env(monkeypatch)
    _use_checkout(monkeypatch, tmp_path, None)
    assert get_version() == "unknown"


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        '"1.63.0"',
        "{}",
        '{".": 163}',
        '{".": null}',
        '{".": "v1.63.0"}',
        '{".": "1.63"}',
        '{".": "1.63.0-rc.1"}',
        '{".": "1.63.0+source"}',
        '{".": "01.63.0"}',
        '{".": "1.63.10000"}',
        '{".": " 1.63.0"}',
        '{".": "1.63.0\\n"}',
        '{".": "1.63.0; echo"}',
        '{".": "\\u0661.63.0"}',
        '{"futureagi": "1.63.0"}',
        b"\xff\xfe\x00",
    ],
)
def test_an_unusable_release_manifest_is_ignored(monkeypatch, tmp_path, content):
    _clear_version_env(monkeypatch)
    _use_checkout(monkeypatch, tmp_path, content)
    assert get_version() == "unknown"


def test_an_oversized_release_manifest_is_ignored(monkeypatch, tmp_path):
    _clear_version_env(monkeypatch)
    padding = " " * config_module._RELEASE_MANIFEST_MAX_BYTES
    _use_checkout(monkeypatch, tmp_path, '{".": "1.63.0"}' + padding)
    assert get_version() == "unknown"


def test_a_directory_in_place_of_the_manifest_is_ignored(monkeypatch, tmp_path):
    _clear_version_env(monkeypatch)
    _use_checkout(monkeypatch, tmp_path, None)
    (tmp_path / ".release-please-manifest.json").mkdir()
    assert get_version() == "unknown"


def test_no_checkout_root_reports_unknown(monkeypatch):
    _clear_version_env(monkeypatch)
    monkeypatch.setattr(config_module, "_SOURCE_CHECKOUT_ROOT", None)
    assert get_version() == "unknown"


def test_checkout_root_is_the_fixed_root_above_the_package():
    """config.py sits at <root>/futureagi/tfc/deployment_telemetry/; the
    lookup uses that <root> only, never the working directory, and finds
    none when the package is not laid out that way (an image copies
    futureagi/ to its working directory)."""
    here = Path(config_module.__file__).resolve()
    root = config_module._SOURCE_CHECKOUT_ROOT
    if here.parents[2].name != "futureagi":
        assert root is None
        return
    assert root == here.parents[3]
    assert here.relative_to(root).parts == (
        "futureagi",
        "tfc",
        "deployment_telemetry",
        "config.py",
    )


def test_this_checkout_reports_its_manifest_release(monkeypatch):
    """Running from a repository checkout, the shipped lookup reads the
    real root manifest."""
    root = config_module._SOURCE_CHECKOUT_ROOT
    if root is None or not (root / ".git").exists():
        pytest.skip("not running from a repository checkout")
    manifest = root / ".release-please-manifest.json"
    _clear_version_env(monkeypatch)
    expected = json.loads(manifest.read_text(encoding="utf-8"))["."]
    assert get_version() == f"v{expected}+source"


def test_deployment_detection(monkeypatch):
    # CI runners set these; they would turn every result below into "ci".
    for name in ("CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FUTURE_AGI_DEPLOYMENT_TYPE", "custom")
    assert detect_deployment_type() == "custom"

    monkeypatch.delenv("FUTURE_AGI_DEPLOYMENT_TYPE")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "kubernetes")
    assert detect_deployment_type() == "kubernetes"

    monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    with patch(
        "tfc.deployment_telemetry.config.os.path.exists",
        return_value=True,
    ):
        assert detect_deployment_type() == "docker"

    with patch(
        "tfc.deployment_telemetry.config.os.path.exists",
        return_value=False,
    ):
        assert detect_deployment_type() == "bare_metal"


def test_oss_deployment_sends_telemetry():
    with patch("tfc.ee_loader.has_ee", return_value=False):
        assert is_self_hosted_deployment() is True


def test_self_hosted_ee_deployment_sends_telemetry():
    with (
        patch("tfc.ee_loader.has_ee", return_value=True),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=False),
    ):
        assert is_self_hosted_deployment() is True


def test_cloud_deployment_does_not_send_telemetry():
    with (
        patch("tfc.ee_loader.has_ee", return_value=True),
        patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
    ):
        assert is_self_hosted_deployment() is False


def test_ee_mode_detection_failure_assumes_self_hosted():
    """Half-installed EE (``DeploymentMode`` symbol missing) must default to
    self-hosted so the install still phones home with a logged warning,
    instead of silently going dark."""
    with (
        patch("tfc.ee_loader.has_ee", return_value=True),
        patch(
            "ee.usage.deployment.DeploymentMode.is_cloud",
            side_effect=AttributeError,
        ),
    ):
        assert is_self_hosted_deployment() is True


def test_unexpected_ee_mode_error_propagates():
    """The narrow ``except (ImportError, AttributeError)`` is intentional —
    a ``RuntimeError`` from ``DeploymentMode.is_cloud`` is a real bug we
    want surfaced, not silently coerced to a deployment-mode answer."""
    import pytest

    with (
        patch("tfc.ee_loader.has_ee", return_value=True),
        patch(
            "ee.usage.deployment.DeploymentMode.is_cloud",
            side_effect=RuntimeError,
        ),
        pytest.raises(RuntimeError),
    ):
        is_self_hosted_deployment()
