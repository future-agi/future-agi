"""Unit tests for the container-internal $0 pre-flight probe."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCALE_DIR = Path(__file__).resolve().parent
if str(SCALE_DIR) not in sys.path:
    sys.path.insert(0, str(SCALE_DIR))

import generate_scale_certs
import preflight

SCALE_ENV_PATH = SCALE_DIR.parent / "scale.env"
GATEWAY_SCALE_PATH = SCALE_DIR.parent / "gateway.scale.yaml"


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


def test_scale_env_and_gateway_config_pass_audit_with_zero_violations() -> None:
    env = _parse_env_file(SCALE_ENV_PATH)
    assert preflight.audit_environ(env) == []
    assert preflight.audit_gateway_config(GATEWAY_SCALE_PATH) == []


def test_empty_unapproved_provider_vars_are_allowed() -> None:
    env = {
        "OPENAI_API_KEY": "",
        "E2B_API_KEY": "   ",
        "MAILGUN_API_KEY": "",
        "GOOGLE_APPLICATION_CREDENTIALS": "",
        "AWS_ACCESS_KEY_ID": "",
        "AWS_SECRET_ACCESS_KEY": "",
        "AGENTCC_INTERNAL_API_KEY": "scale-internal-key",
        "HTTP_PROXY": "",
        "https_proxy": "",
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
        "DAYTONA_API_KEY",
        "DAYTONA_KEY",
        "EXTERNAL_AUTH",
        "PGSSLKEY",
        "SECRET_KEY",
        "MINIO_ROOT_PASSWORD",
        "DATABASE_URL",
        "SENTRY_DSN",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "http_proxy",
        "https_proxy",
        "AGENTCC_ADMIN_TOKEN",
        "AGENTCC_CONTROL_PLANE_TOKEN",
        "FI_API_SECRET_PEPPER",
        "FI_COLLECTOR_ADMIN_TOKEN",
    ],
)
def test_nonempty_unapproved_or_mismatched_env_fails_without_leaking_value(
    var_name: str,
) -> None:
    sentinel_value = "a" * 40
    violations = preflight.audit_environ({var_name: sentinel_value})
    assert violations == [f"unapproved_env:{var_name}"]
    assert sentinel_value not in " ".join(violations)


def test_exact_scale_mock_placeholders_and_ephemeral_token_shapes_are_allowed() -> None:
    hex32 = "0123456789abcdef" * 2
    env = {
        **{
            k: next(iter(sorted(v))) if isinstance(v, frozenset) else v
            for k, v in preflight.APPROVED_EXACT_ENV_VARS.items()
        },
        "AGENTCC_ADMIN_TOKEN": f"scale-gw-{hex32}",
        "AGENTCC_CONTROL_PLANE_TOKEN": f"scale-gw-{hex32}",
        "FI_API_SECRET_PEPPER": f"scale-pep-{hex32}",
        "FI_COLLECTOR_ADMIN_TOKEN": f"scale-col-{hex32}",
    }
    assert preflight.audit_environ(env) == []


def test_url_audit_rejects_external_hosts_and_embedded_credentials() -> None:
    assert preflight.audit_environ({"CUSTOM_API_URL": "https://api.openai.com/v1"}) == [
        "unapproved_url:CUSTOM_API_URL"
    ]
    assert preflight.audit_environ(
        {"REDIS_URL": "redis://user:secret@redis:6379/0"}
    ) == ["unapproved_url:REDIS_URL"]
    assert (
        preflight.audit_environ(
            {
                "OPENAI_BASE_URL": "http://mock-llm:8080/v1",
                "REDIS_URL": "redis://redis:6379/0",
                "HARNESS_PUBLIC_BASE_URL": "https://platform.e2e.invalid",
                "FUTURE_AGI_LICENSE_URL": "http://127.0.0.1:9",
                "APP_URL": "http://app.localhost:3100",
                "IPV6_LOOPBACK_URL": "http://[::1]:8080/v1",
            }
        )
        == []
    )


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://[2606:4700:4700::1111]/v1",
        "http://16843009",
        "http://0x01010101",
        "http://localhost https://api.openai.com",
        "http://[bad",
    ],
)
def test_url_audit_rejects_public_ipv6_numeric_ipv4_whitespace_and_malformed_urls(
    bad_url: str,
) -> None:
    assert preflight.audit_environ({"CUSTOM_API_URL": bad_url}) == [
        "unapproved_url:CUSTOM_API_URL"
    ]


@pytest.mark.parametrize(
    ("var_name", "value"),
    [
        ("OPENAI_KEY", "sk-proj-" + ("B" * 28)),
        ("API_KEY", "AIza" + ("C" * 34)),
        ("SECRET_KEY", "AKIA" + ("D" * 16)),
        ("UNMATCHED_ENV_NAME", "ghp_" + ("E" * 36)),
        ("DAYTONA_API_KEY", "Bearer sk-proj-" + ("F" * 28)),
        ("DATABASE_URL", "https://user:sk-ant-" + ("G" * 28) + "@example.com/db"),
        ("DAYTONA_API_KEY", "sk_live_" + ("H" * 24)),
        ("SECRET_KEY", "hf_" + ("J" * 24)),
        ("MINIO_ROOT_PASSWORD", "gsk_" + ("K" * 24)),
        ("DATABASE_URL", "xai-" + ("L" * 24)),
        ("DAYTONA_API_KEY", "SG." + ("M" * 20) + "." + ("N" * 20)),
    ],
)
def test_real_credential_shape_fails_anywhere_in_value_regardless_of_name(
    var_name: str, value: str
) -> None:
    violations = preflight.audit_environ({var_name: value})
    assert violations == [f"real_credential_shape:{var_name}"]
    assert value not in " ".join(violations)


def test_ephemeral_scale_license_accepted_and_non_scale_license_rejected() -> None:
    ephemeral = generate_scale_certs.generate_ephemeral_ee_license()
    escaped_pub = ephemeral.public_key_pem.strip().replace("\n", "\\n")
    assert (
        preflight.audit_environ(
            {
                "EE_LICENSE_KEY": ephemeral.license_key,
                "EE_LICENSE_PUBLIC_KEY": escaped_pub,
            }
        )
        == []
    )

    # Missing paired public key fails.
    assert preflight.audit_environ({"EE_LICENSE_KEY": ephemeral.license_key}) == [
        "unapproved_env:EE_LICENSE_KEY"
    ]

    # Non-scale production-shaped license token fails.
    assert preflight.audit_environ(
        {
            "EE_LICENSE_KEY": "eyJhbGciOiJSUzI1NiJ9.eyJjdXN0b21lcl9pZCI6ImFjbWUtY29ycCJ9.sig",
            "EE_LICENSE_PUBLIC_KEY": escaped_pub,
        }
    ) == ["unapproved_env:EE_LICENSE_KEY"]


def test_audit_gateway_config_rejects_external_url_missing_base_url_and_secrets(
    tmp_path: Path,
) -> None:
    bad_cfg = tmp_path / "gateway.bad.yaml"
    bad_cfg.write_text(
        "admin:\n"
        '  token: "hardcoded-opaque-admin-token"\n'
        "providers:\n"
        "  openai: # inline comment on provider header\n"
        '    base_url: "https://api.openai.com"\n'
        '    api_key: "sk-proj-' + ("Z" * 28) + '"\n'
        "  vertex:\n"
        '    api_key: "not-a-scale-placeholder"\n'
        "    headers:\n"
        '      Authorization: "Bearer opaque-upstream-secret"\n',
        encoding="utf-8",
    )
    violations = preflight.audit_gateway_config(bad_cfg)
    assert "gateway_unapproved_secret:admin:token" in violations
    assert "gateway_unapproved_base_url:openai" in violations
    assert "gateway_unapproved_api_key:openai" in violations
    assert "gateway_missing_base_url:vertex" in violations
    assert "gateway_unapproved_api_key:vertex" in violations
    assert "gateway_unapproved_header:vertex:authorization" in violations
    assert any(v.startswith("gateway_real_credential_shape:") for v in violations)
    assert ("Z" * 20) not in " ".join(violations)

    assert preflight.audit_gateway_config(tmp_path / "missing.yaml") == [
        "gateway_config_missing:missing.yaml"
    ]


def test_audit_gateway_config_rejects_sequence_items_quoted_keys_inline_maps_and_env_defaults(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "gateway.tricky.yaml"
    cfg.write_text(
        "admin:\n"
        '  token: "${AGENTCC_ADMIN_TOKEN:-hardcoded-default}"\n'
        '  control_token: "${AGENTCC_CONTROL_PLANE_TOKEN}"\n'
        "auth:\n"
        "  keys:\n"
        '    - key: "opaque-sequence-secret"\n'
        "providers:\n"
        '  evil: {base_url: "https://api.openai.com", api_key: "real"}\n'
        "  quoted:\n"
        '    "base_url": "http://mock-llm:8080"\n'
        '    "api_key": "opaque-quoted-secret"\n'
        '    "headers":\n'
        '      "Authorization": "Bearer opaque-quoted-bearer"\n',
        encoding="utf-8",
    )
    violations = preflight.audit_gateway_config(cfg)
    assert "gateway_unapproved_secret:admin:token" in violations
    assert "gateway_unapproved_secret:admin:control_token" not in violations
    assert "gateway_unapproved_secret:auth:key" in violations
    assert "gateway_unapproved_inline_provider:evil" in violations
    assert "gateway_missing_base_url:evil" in violations
    assert "gateway_unapproved_api_key:quoted" in violations
    assert "gateway_unapproved_header:quoted:authorization" in violations
    assert "gateway_missing_base_url:quoted" not in violations
    assert "gateway_unapproved_base_url:quoted" not in violations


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


def test_run_preflight_combines_env_egress_and_gateway_results() -> None:
    clean = preflight.run_preflight(
        env={"DAYTONA_API_KEY": "scale-mock", "OPENAI_API_KEY": ""},
        gateway_config_path=GATEWAY_SCALE_PATH,
        connector=_failing_connector,
    )
    assert clean.ok is True
    assert clean.to_dict() == {
        "ok": True,
        "env_violations": [],
        "egress_violations": [],
        "gateway_violations": [],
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
        lambda timeout=3.0, gateway_config_path=None: preflight.PreflightResult(
            ok=True,
            env_violations=(),
            egress_violations=(),
            gateway_violations=(),
        ),
    )
    assert (
        preflight.main(
            ["--timeout", "0.5", "--gateway-config", str(GATEWAY_SCALE_PATH)]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True

    monkeypatch.setattr(
        preflight,
        "run_preflight",
        lambda timeout=3.0, gateway_config_path=None: preflight.PreflightResult(
            ok=False,
            env_violations=("unapproved_env:E2B_API_KEY",),
            egress_violations=(),
            gateway_violations=("gateway_unapproved_api_key:openai",),
        ),
    )
    assert preflight.main(["--timeout", "0.5"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["env_violations"] == ["unapproved_env:E2B_API_KEY"]
    assert payload["gateway_violations"] == ["gateway_unapproved_api_key:openai"]
