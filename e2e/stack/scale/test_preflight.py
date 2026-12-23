"""Unit tests for the container-internal $0 pre-flight probe."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCALE_DIR = Path(__file__).resolve().parent
if str(SCALE_DIR) not in sys.path:
    sys.path.insert(0, str(SCALE_DIR))

import preflight

SCALE_ENV_PATH = SCALE_DIR.parent / "scale.env"


def _parse_env_file(path: Path) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def _failing_connector(target: tuple[str, int], timeout: float) -> object:
    raise OSError(f"network unreachable: {target[0]}:{target[1]} (timeout={timeout})")


def test_scale_env_passes_audit_with_zero_violations() -> None:
    env = _parse_env_file(SCALE_ENV_PATH)
    assert preflight.audit_environ(env) == []


def test_empty_unapproved_provider_vars_are_allowed() -> None:
    env = {
        "OPENAI_API_KEY": "",
        "E2B_API_KEY": "   ",
        "MAILGUN_API_KEY": "",
        "GOOGLE_APPLICATION_CREDENTIALS": "",
        "AWS_ACCESS_KEY_ID": "",
        "AWS_SECRET_ACCESS_KEY": "",
        "AGENTCC_INTERNAL_API_KEY": "scale-internal-key",
    }
    assert preflight.audit_environ(env) == []


@pytest.mark.parametrize(
    "var_name",
    [
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "E2B_API_KEY",
        "MAILGUN_API_KEY",
        "LIVEKIT_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_API_KEY",
        "CUSTOM_PROVIDER_TOKEN",
    ],
)
def test_nonempty_unapproved_env_fails_without_leaking_value(var_name: str) -> None:
    sentinel_value = "synthetic-unapproved-sentinel-value"
    violations = preflight.audit_environ({var_name: sentinel_value})
    assert violations == [f"unapproved_env:{var_name}"]
    assert sentinel_value not in " ".join(violations)


def test_exact_scale_mock_placeholders_are_allowed() -> None:
    env = dict(preflight.APPROVED_PLACEHOLDER_ENV_VARS)
    assert preflight.audit_environ(env) == []


def test_real_credential_shape_inside_placeholder_var_fails() -> None:
    synthetic_openai_shape = "sk-proj-" + ("A" * 28)
    violations = preflight.audit_environ({"OPENAI_API_KEY": synthetic_openai_shape})
    assert violations == ["real_credential_shape:OPENAI_API_KEY"]
    assert synthetic_openai_shape not in " ".join(violations)


def test_real_credential_shape_inside_allowlisted_var_fails() -> None:
    synthetic_openai_shape = "sk-proj-" + ("A" * 28)
    violations = preflight.audit_environ(
        {"AGENTCC_INTERNAL_API_KEY": synthetic_openai_shape}
    )
    assert violations == ["real_credential_shape:AGENTCC_INTERNAL_API_KEY"]
    assert synthetic_openai_shape not in " ".join(violations)


@pytest.mark.parametrize(
    ("var_name", "value"),
    [
        ("OPENAI_KEY", "sk-proj-" + ("B" * 28)),
        ("API_KEY", "AIza" + ("C" * 34)),
        ("SECRET_KEY", "AKIA" + ("D" * 16)),
        ("UNMATCHED_ENV_NAME", "ghp_" + ("E" * 36)),
    ],
)
def test_real_credential_shape_fails_regardless_of_env_var_name(
    var_name: str, value: str
) -> None:
    violations = preflight.audit_environ({var_name: value})
    assert violations == [f"real_credential_shape:{var_name}"]
    assert value not in " ".join(violations)


def test_egress_probe_passes_when_all_targets_fail() -> None:
    assert (
        preflight.check_egress_blocked(
            targets=(("1.1.1.1", 443), ("api.openai.com", 443)),
            timeout=0.5,
            connector=_failing_connector,
        )
        == []
    )


def test_egress_probe_fails_and_closes_socket_when_any_target_connects() -> None:
    closed: list[str] = []

    class FakeSocket:
        def __init__(self, label: str) -> None:
            self._label = label

        def close(self) -> None:
            closed.append(self._label)

    def mixed_connector(target: tuple[str, int], _timeout: float) -> object:
        if target == ("1.1.1.1", 443):
            return FakeSocket("1.1.1.1:443")
        raise OSError("network unreachable")

    violations = preflight.check_egress_blocked(
        targets=(("1.1.1.1", 443), ("api.openai.com", 443)),
        timeout=0.5,
        connector=mixed_connector,
    )
    assert violations == ["egress_allowed:1.1.1.1:443"]
    assert closed == ["1.1.1.1:443"]


def test_run_preflight_combines_env_and_egress_results() -> None:
    clean = preflight.run_preflight(
        env={"DAYTONA_API_KEY": "scale-mock", "OPENAI_API_KEY": ""},
        connector=_failing_connector,
    )
    assert clean.ok is True
    assert clean.to_dict() == {
        "ok": True,
        "env_violations": [],
        "egress_violations": [],
    }

    class DummySock:
        def close(self) -> None:
            pass

    dirty = preflight.run_preflight(
        env={"E2B_API_KEY": "leaked-placeholder"},
        connector=lambda _target, _timeout: DummySock(),
    )
    assert dirty.ok is False
    assert dirty.env_violations == ("unapproved_env:E2B_API_KEY",)
    assert dirty.egress_violations == (
        "egress_allowed:1.1.1.1:443",
        "egress_allowed:api.openai.com:443",
    )


def test_cli_main_exits_zero_on_pass_and_one_on_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        preflight,
        "run_preflight",
        lambda timeout=3.0: preflight.PreflightResult(
            ok=True, env_violations=(), egress_violations=()
        ),
    )
    assert preflight.main(["--timeout", "0.5"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True

    monkeypatch.setattr(
        preflight,
        "run_preflight",
        lambda timeout=3.0: preflight.PreflightResult(
            ok=False,
            env_violations=("unapproved_env:E2B_API_KEY",),
            egress_violations=(),
        ),
    )
    assert preflight.main(["--timeout", "0.5"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["env_violations"] == ["unapproved_env:E2B_API_KEY"]
