"""Contract tests for RabbitMQ compose credentials and loopback port bindings."""

from __future__ import annotations

from pathlib import Path

import yaml

_COMPOSE_PATH = Path(__file__).resolve().parents[2] / "docker-compose.yml"


def test_rabbitmq_service_requires_credentials_and_binds_loopback_ports():
    compose = yaml.safe_load(_COMPOSE_PATH.read_text(encoding="utf-8"))
    rabbitmq = compose["services"]["rabbitmq"]

    env = rabbitmq["environment"]
    user_expr = env["RABBITMQ_DEFAULT_USER"]
    pass_expr = env["RABBITMQ_DEFAULT_PASS"]
    assert user_expr.startswith("${RABBITMQ_USER:?")
    assert pass_expr.startswith("${RABBITMQ_PASSWORD:?")
    assert ":-" not in user_expr
    assert ":-" not in pass_expr

    ports = rabbitmq["ports"]
    assert ports
    assert all(str(port).startswith("127.0.0.1:") for port in ports)
