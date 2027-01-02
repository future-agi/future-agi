"""Error text of a connected app must not hold the worker, however long it is."""

import time

import pytest
from pydantic import ValidationError, create_model

from ee.falcon_ai.agent import AgentLoop

SCHEMA = '\n\nExpected schema: {"type": "object"}\n\nYou sent: {}'


@pytest.mark.parametrize("missing", [1, 3, 30])
def test_missing_fields_are_named_as_pydantic_reports_them(missing):
    names = [f"field_{index}" for index in range(missing)]
    model = create_model("Input", **dict.fromkeys(names, (str, ...)))
    with pytest.raises(ValidationError) as error:
        model.model_validate({})

    cleaned = AgentLoop._clean_error_message(f"{error.value}{SCHEMA}")
    assert cleaned == f"Missing required fields: {', '.join(names)}{SCHEMA}"


@pytest.mark.parametrize("text", ["a", "_", "a" + " " * 99], ids=["a", "_", "gaps"])
def test_a_long_error_text_takes_no_time(text):
    long = (text * 20_000)[:20_000]
    # Processor time, so that a busy machine does not count. It was 10 seconds.
    started = time.process_time()
    cleaned = AgentLoop._clean_error_message(f"{long}{SCHEMA}")
    assert time.process_time() - started < 2
    assert cleaned == f"{long[:200]}{SCHEMA}"
