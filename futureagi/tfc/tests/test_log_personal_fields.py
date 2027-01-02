"""Tests for personal field removal and message-free exception rendering."""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tfc.logging.config import get_logging_config, get_processors
from tfc.logging.processors import (
    drop_personal_fields,
    render_exc_info_without_messages,
)
from tfc.logging.temporal.logger import configure_temporal_logging

pytestmark = pytest.mark.unit


def test_drop_personal_fields_removes_email_and_address_keys_and_keeps_ids():
    event = {
        "event": "request_finished",
        "user_id": "user-123",
        "organization_id": "org-456",
        "user_email": "alice@example.test",
        "email": "bob@example.test",
        "operator_email": "ops@example.test",
        "target_email": "target@example.test",
        "ip": "198.51.100.1",
        "client_ip": "198.51.100.2",
        "remote_addr": "198.51.100.3",
    }

    cleaned = drop_personal_fields(None, "info", dict(event))

    assert cleaned == {
        "event": "request_finished",
        "user_id": "user-123",
        "organization_id": "org-456",
    }


def test_drop_personal_fields_is_installed_at_end_of_all_log_chains(tmp_path):
    processors = get_processors()
    assert processors[-1] is drop_personal_fields
    assert render_exc_info_without_messages in processors

    cfg = get_logging_config(str(tmp_path))
    foreign_chain = cfg["formatters"]["structured"]["foreign_pre_chain"]
    assert foreign_chain[-1] is drop_personal_fields
    assert render_exc_info_without_messages in foreign_chain

    with patch("tfc.logging.temporal.logger.structlog.configure") as mock_cfg:
        configure_temporal_logging()
    temporal_processors = mock_cfg.call_args.kwargs["processors"]
    assert drop_personal_fields in temporal_processors


@pytest.mark.parametrize(
    "logger_name",
    [
        "temporalio",
        "temporalio.activity",
        "django.request",
        "django_structlog.middlewares.request",
    ],
)
def test_render_exc_info_without_messages_strips_message_for_listed_loggers(
    logger_name,
):
    secret_addr = "person-99@example.test"
    try:
        raise ValueError(f"failed for {secret_addr}")
    except ValueError as exc:
        exc_info = (type(exc), exc, exc.__traceback__)

    event = {"event": "failed", "exc_info": exc_info}
    logger = SimpleNamespace(name=logger_name)

    result = render_exc_info_without_messages(logger, "error", event)

    assert "exc_info" not in result
    assert "ValueError" in result["exception"]
    assert secret_addr not in result["exception"]


def test_render_exc_info_without_messages_leaves_other_loggers_untouched():
    try:
        raise RuntimeError("keep me")
    except RuntimeError as exc:
        exc_info = (type(exc), exc, exc.__traceback__)

    record = logging.LogRecord(
        "app.custom", logging.ERROR, __file__, 1, "msg", (), exc_info
    )
    event = {"event": "failed", "exc_info": exc_info, "_record": record}

    result = render_exc_info_without_messages(None, "error", event)

    assert result["exc_info"] == exc_info
    assert "exception" not in result
