"""The LLM usage log is best-effort and stays quiet where its table is absent."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException

from agentic_eval.core.llm import llm as llm_module

ROW = {
    "Timestamp": 1765800000.0,
    "LLMModelName": "gpt-4o",
    "ServiceName": "openai",
    "RequestBody": "hello",
    "ResponseBody": "hi",
    "RequestTokens": 0,
    "ResponseTokens": 0,
    "ResponseTime": 0.1,
}


@pytest.fixture
def usage_log(monkeypatch):
    clock = SimpleNamespace(now=5000.0)
    connect = Mock()
    logger = Mock()
    monkeypatch.setattr(llm_module, "Client", connect)
    monkeypatch.setattr(llm_module, "logger", logger)
    monkeypatch.setattr(llm_module, "_llm_logs_missing_until", 0.0)
    monkeypatch.setattr(
        llm_module, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    return SimpleNamespace(clock=clock, connect=connect, logger=logger)


def test_a_missing_table_is_not_asked_again_for_each_completion(usage_log):
    execute = usage_log.connect.return_value.execute
    execute.side_effect = ServerException("no llm_logs", ErrorCodes.UNKNOWN_TABLE)

    for _ in range(3):
        llm_module.log_to_clickhouse(ROW)

    usage_log.connect.assert_called_once()
    usage_log.logger.exception.assert_not_called()

    # The table can be created later, so it is looked for again.
    execute.side_effect = None
    usage_log.clock.now += llm_module._LLM_LOGS_RECHECK_SECONDS
    llm_module.log_to_clickhouse(ROW)
    llm_module.log_to_clickhouse(ROW)
    assert usage_log.connect.call_count == 3


def test_other_failures_are_reported_and_tried_again(usage_log):
    usage_log.connect.return_value.execute.side_effect = ServerException(
        "stopped", ErrorCodes.TIMEOUT_EXCEEDED
    )

    llm_module.log_to_clickhouse(ROW)
    llm_module.log_to_clickhouse(ROW)

    assert usage_log.connect.call_count == 2
    assert usage_log.logger.exception.call_count == 2
