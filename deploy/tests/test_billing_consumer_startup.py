"""Deploy & configuration tests verifying automatic billing_consumer startup
across Standalone supervisord, Docker Compose, and Helm worker deployments."""

from __future__ import annotations

import configparser
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_standalone_supervisord_wires_billing_consumer_program():
    conf_path = ROOT / "deploy" / "standalone" / "supervisord.conf"
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(conf_path.read_text(encoding="utf-8"))

    section = "program:billing_consumer"
    assert parser.has_section(section), f"Missing [{section}] in {conf_path}"
    cfg = parser[section]
    assert "ee.usage.services.consumer_startup" in cfg["command"]
    assert "/opt/futureagi/bin/after-bootstrap" in cfg["command"]
    # Every program runs as the container's user (uid 10001); no section sets user=.
    assert "user" not in cfg
    assert cfg["directory"] == "/app/backend"
    # after-bootstrap holds it, like the API, until the bootstrap is done: only
    # the bootstrap has to come first.
    assert int(cfg["priority"]) > int(parser["program:bootstrap"]["priority"])
    assert cfg["exitcodes"] == "0"
    assert cfg["autorestart"] == "unexpected"
    assert cfg["startsecs"] == "0"


def test_compose_files_wire_auto_start_billing_consumer():
    standalone = yaml.safe_load(
        (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    app_env = standalone["services"]["app"]["environment"]
    assert "AUTO_START_BILLING_CONSUMER" in app_env
    assert app_env["AUTO_START_BILLING_CONSUMER"] == "${AUTO_START_BILLING_CONSUMER:-true}"
    assert "USAGE_EVENTS_ENABLED" in app_env

    distributed = yaml.safe_load(
        (ROOT / "docker-compose.distributed.yml").read_text(encoding="utf-8")
    )
    worker_env = distributed["services"]["worker"]["environment"]
    assert "AUTO_START_BILLING_CONSUMER" in worker_env
    assert (
        worker_env["AUTO_START_BILLING_CONSUMER"]
        == "${AUTO_START_BILLING_CONSUMER:-true}"
    )


def test_helm_worker_deployment_wires_auto_start_billing_consumer():
    tpl = (
        ROOT
        / "deploy"
        / "helm"
        / "futureagi"
        / "templates"
        / "worker"
        / "deployment.yaml"
    ).read_text(encoding="utf-8")
    assert '"AUTO_START_BILLING_CONSUMER" "true"' in tpl
    assert re.search(
        r'if\s+eq\s+\(toString\s+\$q\.name\)\s+"default".*AUTO_START_BILLING_CONSUMER',
        tpl,
        flags=re.DOTALL,
    )
