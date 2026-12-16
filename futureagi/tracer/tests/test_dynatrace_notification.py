"""Isolated actual-function contracts; no Django bootstrap or outbound requests.

Run with --noconftest -o addopts='' to avoid the database suite's conftest.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, **namespace):
    tree = ast.parse(path.read_text())
    node = next(
        (
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == name
        ),
        None,
    )
    assert node is not None, f"Missing implementation: {name}"
    node.decorator_list = []
    for arg in node.args.args:
        arg.annotation = None
    node.returns = None
    exec(
        compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace
    )
    return namespace[name]


def sender(**overrides):
    namespace = {
        "post_webhook": Mock(),
        "validate_webhook_url": Mock(),
        "logger": Mock(),
    }
    namespace.update(overrides)
    return load_function(
        ROOT / "utils/monitor.py", "_send_dynatrace_notification", **namespace
    ), namespace


def monitor():
    return SimpleNamespace(
        id="monitor-1",
        name="Latency",
        metric=None,
        metric_type="latency",
        project_id="project-1",
        project=SimpleNamespace(name="Demo"),
        dynatrace_environment_url="https://tenant.example.test/e/environment/",
        dynatrace_api_token="test-only-secret",
    )


def test_payload_headers_and_https_policy():
    send, ns = sender()
    send(monitor(), "Threshold breached", "critical", 50, 40)
    ns["validate_webhook_url"].assert_called_once_with(
        "https://tenant.example.test/e/environment/", https_only=True
    )
    args, kwargs = ns["post_webhook"].call_args
    assert args == ("https://tenant.example.test/e/environment/api/v2/events/ingest",)
    assert kwargs["headers"]["Authorization"] == "Api-Token test-only-secret"
    assert kwargs["json"] == {
        "eventType": "CUSTOM_ALERT",
        "title": "Threshold breached",
        "properties": {
            "monitor_id": "monitor-1",
            "monitor_name": "Latency",
            "metric": "latency",
            "threshold": "40",
            "observed_value": "50",
            "project_id": "project-1",
            "project_name": "Demo",
            "alert_type": "critical",
        },
    }


@pytest.mark.parametrize("boundary", ["validate_webhook_url", "post_webhook"])
def test_failures_are_isolated_and_redacted(boundary):
    send, ns = sender(**{boundary: Mock(side_effect=ValueError("test-only-secret"))})
    send(monitor(), "private message", "critical", 50, 40)
    ns["logger"].error.assert_called_once_with(
        "monitor_dynatrace_failed", monitor_id="monitor-1"
    )
    assert "test-only-secret" not in str(ns["logger"].mock_calls)
    if boundary == "validate_webhook_url":
        ns["post_webhook"].assert_not_called()


@pytest.mark.parametrize("configuration", ["empty", "missing"])
def test_missing_configuration_skips(configuration):
    send, ns = sender()
    value = monitor()
    if configuration == "empty":
        value.dynatrace_api_token = ""
    else:
        del value.dynatrace_environment_url
        del value.dynatrace_api_token
    send(value, "message", "warning")
    ns["post_webhook"].assert_not_called()


def test_serializer_token_is_write_only():
    tree = ast.parse((ROOT / "serializers/monitor.py").read_text())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "UserAlertMonitorSerializer"
    )
    field = next(
        (
            n
            for n in cls.body
            if isinstance(n, ast.Assign)
            and any(
                isinstance(t, ast.Name) and t.id == "dynatrace_api_token"
                for t in n.targets
            )
        ),
        None,
    )
    assert field is not None
    from rest_framework import serializers

    ns = {"serializers": serializers}
    exec(compile(ast.Module(body=[field], type_ignores=[]), "field", "exec"), ns)

    class ContractSerializer(serializers.Serializer):
        dynatrace_api_token = ns["dynatrace_api_token"]

    assert ContractSerializer(monitor()).data == {}


def test_serializer_url_policy():
    from rest_framework import serializers

    class Blocked(Exception):
        pass

    policy = Mock(side_effect=Blocked("blocked"))
    validate = load_function(
        ROOT / "serializers/monitor.py",
        "validate_dynatrace_environment_url",
        validate_webhook_url=policy,
        SsrfBlocked=Blocked,
        serializers=serializers,
    )
    with pytest.raises(serializers.ValidationError):
        validate(None, "http://example.test")
    policy.assert_called_once_with("http://example.test", https_only=True)


@pytest.mark.parametrize("suffix", ["#", "#fragment", "?"])
def test_serializer_rejects_fragment_and_query_delimiters(suffix):
    from rest_framework import serializers

    from tfc.utils.ssrf_guard import SsrfBlocked
    from tfc.utils.webhook_delivery import validate_webhook_url

    # Exercise real syntax validation without DNS or outbound requests.
    policy = lambda url, **kwargs: validate_webhook_url(url, resolve=False, **kwargs)  # noqa: E731
    validate = load_function(
        ROOT / "serializers/monitor.py",
        "validate_dynatrace_environment_url",
        validate_webhook_url=policy,
        SsrfBlocked=SsrfBlocked,
        serializers=serializers,
    )
    with pytest.raises(serializers.ValidationError):
        validate(None, "https://tenant.example.test/" + suffix)


@pytest.mark.parametrize("suffix", ["#", "#fragment", "?"])
def test_sender_rejects_fragment_and_query_delimiters(suffix):
    from tfc.utils.webhook_delivery import validate_webhook_url

    policy = lambda url, **kwargs: validate_webhook_url(url, resolve=False, **kwargs)  # noqa: E731
    send, ns = sender(validate_webhook_url=policy)
    value = monitor()
    value.dynatrace_environment_url = "https://tenant.example.test/" + suffix
    send(value, "message", "critical")
    ns["post_webhook"].assert_not_called()
    ns["logger"].error.assert_called_once_with(
        "monitor_dynatrace_failed", monitor_id="monitor-1"
    )


def test_detail_serializer_excludes_token():
    tree = ast.parse((ROOT / "serializers/monitor.py").read_text())
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "UserAlertMonitorDetailSerializer"
    )
    meta = next(n for n in cls.body if isinstance(n, ast.ClassDef) and n.name == "Meta")
    exclude = next(
        n.value
        for n in meta.body
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "exclude" for t in n.targets)
    )
    assert "dynatrace_api_token" in ast.literal_eval(exclude)


@pytest.mark.parametrize(
    "url",
    [
        "http://receiver.invalid",
        "https://127.0.0.1",
        "https://user:pass@receiver.invalid",
        "https://receiver.invalid/#fragment",
    ],
)
def test_real_url_policy_at_serializer_and_sender(url):
    from rest_framework import serializers

    from tfc.utils.ssrf_guard import SsrfBlocked
    from tfc.utils.webhook_delivery import validate_webhook_url

    validate = load_function(
        ROOT / "serializers/monitor.py",
        "validate_dynatrace_environment_url",
        validate_webhook_url=validate_webhook_url,
        SsrfBlocked=SsrfBlocked,
        serializers=serializers,
    )
    with pytest.raises(serializers.ValidationError):
        validate(None, url)
    send, ns = sender(validate_webhook_url=validate_webhook_url)
    value = monitor()
    value.dynatrace_environment_url = url
    send(value, "message", "critical")
    ns["post_webhook"].assert_not_called()
    ns["logger"].error.assert_called_once()


def test_trigger_dispatches_dynatrace_after_existing_channels():
    from contextlib import nullcontext

    calls = Mock()
    model = Mock()
    model.objects.select_for_update.return_value.filter.return_value.values_list.return_value.first.return_value = "monitor-1"
    trigger = load_function(
        ROOT / "utils/monitor.py",
        "_handle_alert_trigger",
        transaction=SimpleNamespace(atomic=nullcontext),
        UserAlertMonitor=model,
        UserAlertMonitorLog=Mock(),
        logger=Mock(),
        _send_alert_email=calls.email,
        _send_slack_notification=calls.slack,
        _send_webhook_notification=calls.webhook,
        _send_pagerduty_notification=calls.pagerduty,
        _send_dynatrace_notification=calls.dynatrace,
    )
    value = monitor()
    value.pk = value.id
    trigger(value, "message", "critical", current_value=50, threshold_value=40)
    assert [c[0] for c in calls.mock_calls] == [
        "email",
        "slack",
        "webhook",
        "pagerduty",
        "dynatrace",
    ]
    calls.dynatrace.assert_called_once_with(value, "message", "critical", 50, 40)
