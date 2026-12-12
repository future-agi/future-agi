from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_bin_install_provisions_sql_workbench_principal():
    install_text = (ROOT / "bin" / "install").read_text(encoding="utf-8")
    secrets_text = (ROOT / "bin" / "lib" / "secrets.sh").read_text(encoding="utf-8")

    assert "provision_sql_service" in install_text
    assert "SQL_WORKBENCH_CH_USER" in install_text
    assert "SQL_WORKBENCH_CH_PASSWORD" in install_text
    assert "SQL_WORKBENCH_CH_USER" in secrets_text
    assert "SQL_WORKBENCH_CH_PASSWORD" in secrets_text


def test_helm_networkpolicy_defines_serving_egress_policy():
    np_text = (
        ROOT / "deploy" / "helm" / "futureagi" / "templates" / "networkpolicy.yaml"
    ).read_text(encoding="utf-8")
    assert "serving-egress" in np_text
    assert "169.254.0.0/16" in np_text
    assert '"Egress"' in np_text


def test_env_examples_keep_telemetry_disabled_by_default():
    prod_env = (ROOT / "deploy" / ".env.production.example").read_text(encoding="utf-8")
    app_env = (ROOT / "futureagi" / ".env.example").read_text(encoding="utf-8")
    assert "FUTURE_AGI_TELEMETRY_DISABLED=true" in prod_env
    assert "FUTURE_AGI_TELEMETRY_DISABLED=false" not in prod_env
    assert "FUTURE_AGI_TELEMETRY_DISABLED=true" in app_env
    assert "FUTURE_AGI_TELEMETRY_DISABLED=false" not in app_env


def test_helm_defaults_opt_in_telemetry_and_fail_closed_public_url_gates():
    values_text = (ROOT / "deploy" / "helm" / "futureagi" / "values.yaml").read_text(
        encoding="utf-8"
    )
    env_tpl = (
        ROOT / "deploy" / "helm" / "futureagi" / "templates" / "_env.tpl"
    ).read_text(encoding="utf-8")
    validate_tpl = (
        ROOT / "deploy" / "helm" / "futureagi" / "templates" / "validate.yaml"
    ).read_text(encoding="utf-8")

    assert "\n  telemetry: false\n" in values_text
    assert '"FUTURE_AGI_ANALYTICS"' in env_tpl
    assert '"FUTURE_AGI_TELEMETRY_DISABLED"' in env_tpl
    assert "config.allowedHosts cannot be '*'" in validate_tpl
    assert "config.corsAllowedOrigins cannot be '*'" in validate_tpl
    assert (
        "production install with external postgres requires a public API URL"
        in validate_tpl
    )
    assert (
        "production install with external postgres requires a public UI URL"
        in validate_tpl
    )
