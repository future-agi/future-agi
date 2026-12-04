import json

import pytest
import structlog
from structlog.testing import LogCapture

from agentic_eval.core_evals.fi_loaders import base_loader
from agentic_eval.core_evals.fi_loaders.base_loader import BaseLoader, LoadFormat
from agentic_eval.core_evals.fi_loaders.loader import Loader

RECORDS = [
    {"query": "q1", "context": ["c1"], "response": "r1"},
    {"query": "q2", "context": ["c2"], "response": "r2"},
]


class DummyLoader(BaseLoader):
    def __init__(self):
        self._raw_dataset = []
        self._processed_dataset = []

    def process(self):
        self._processed_dataset = [{"processed": item} for item in self._raw_dataset]
        return self._processed_dataset

    def load_fi_inferences(self, data: dict):
        raise NotImplementedError


@pytest.fixture
def log_capture(monkeypatch):
    """Capture structlog events with positional args already rendered.

    The module logger may already be bound and cached by an earlier test, so it
    is rebound here, and the previous global config is restored afterwards.
    """
    previous = structlog.get_config()
    cap = LogCapture()
    structlog.configure(
        processors=[structlog.stdlib.PositionalArgumentsFormatter(), cap],
        cache_logger_on_first_use=False,
    )
    monkeypatch.setattr(
        base_loader, "logger", structlog.get_logger(base_loader.__name__)
    )
    yield cap
    structlog.configure(**previous)


def _write_jsonl(path, records, prefix=""):
    path.write_text(
        prefix + "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
    )


def test_load_jsonl_parses_records_and_skips_blank_lines(tmp_path):
    path = tmp_path / "dataset.jsonl"
    path.write_text(
        json.dumps(RECORDS[0]) + "\n\n   \n" + json.dumps(RECORDS[1]) + "\n",
        encoding="utf-8",
    )
    loader = DummyLoader()

    result = loader.load(LoadFormat.JSONL.value, filename=str(path))

    assert loader.raw_dataset == RECORDS
    assert result == [{"processed": r} for r in RECORDS]


def test_load_jsonl_matches_json_for_same_records(tmp_path):
    json_path = tmp_path / "dataset.json"
    json_path.write_text(json.dumps(RECORDS), encoding="utf-8")
    jsonl_path = tmp_path / "dataset.jsonl"
    _write_jsonl(jsonl_path, RECORDS)

    from_json = DummyLoader().load(LoadFormat.JSON.value, filename=str(json_path))
    from_jsonl = DummyLoader().load(LoadFormat.JSONL.value, filename=str(jsonl_path))

    assert from_jsonl == from_json


def test_load_jsonl_ignores_leading_byte_order_mark(tmp_path):
    path = tmp_path / "dataset.jsonl"
    _write_jsonl(path, RECORDS, prefix="﻿")

    assert DummyLoader().load_jsonl(str(path)) == [{"processed": r} for r in RECORDS]


def test_load_jsonl_reports_invalid_line_number(tmp_path):
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(RECORDS[0]) + "\n{not-json}\n", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError, match="JSONL line 2"):
        DummyLoader().load_jsonl(str(path))


def test_load_jsonl_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        DummyLoader().load_jsonl(str(tmp_path / "missing.jsonl"))


def test_load_jsonl_works_with_generic_loader(tmp_path):
    path = tmp_path / "dataset.jsonl"
    _write_jsonl(path, [{"query": "q", "context": ["c"], "response": "r"}])

    result = Loader().load(LoadFormat.JSONL.value, filename=str(path))

    assert result == [
        {"query": "q", "context": ["c"], "response": "r", "expected_response": None}
    ]


def test_load_jsonl_error_log_renders_message(tmp_path, log_capture):
    path = tmp_path / "dataset.jsonl"
    path.write_text("{not-json}\n", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError) as exc_info:
        DummyLoader().load_jsonl(str(path))

    events = [e for e in log_capture.entries if e["log_level"] == "error"]
    assert [e["event"] for e in events] == [
        f"Error loading JSONL: {exc_info.value}"
    ]
    assert "JSONL line 1" in events[0]["event"]


def test_load_json_error_log_renders_message(tmp_path, log_capture):
    path = tmp_path / "dataset.json"
    path.write_text("{not-json}", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError) as exc_info:
        DummyLoader().load_json(str(path))

    events = [e for e in log_capture.entries if e["log_level"] == "error"]
    assert [e["event"] for e in events] == [f"Error loading JSON: {exc_info.value}"]
