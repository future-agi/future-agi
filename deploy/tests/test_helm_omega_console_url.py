import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_helm_wires_frontend_omega_console_url():
    values = (REPO_ROOT / "deploy/helm/futureagi/values.yaml").read_text()
    assert "omegaConsoleUrl:" in values

    schema = json.loads(
        (REPO_ROOT / "deploy/helm/futureagi/values.schema.json").read_text()
    )
    fe_props = schema["properties"]["frontend"]["properties"]
    assert "omegaConsoleUrl" in fe_props
    assert fe_props["omegaConsoleUrl"]["type"] == "string"

    deploy_tpl = (
        REPO_ROOT / "deploy/helm/futureagi/templates/frontend/deployment.yaml"
    ).read_text()
    assert 'set $env "VITE_OMEGA_CONSOLE_URL"' in deploy_tpl


def test_vite_config_proxies_omega_console_and_api_in_dev():
    vite_cfg = (REPO_ROOT / "frontend/vite.config.js").read_text()
    assert '"/omega/console"' in vite_cfg
    assert '"/omega/api"' in vite_cfg
