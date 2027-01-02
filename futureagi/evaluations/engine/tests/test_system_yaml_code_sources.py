"""The shipped eval code is read once per process, however many callers ask first."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentic_eval.core_evals.fi_evals.function.earlier_builtin_code import (
    EARLIER_BUILTIN_CODE,
)
from evaluations.engine import instance as instance_module
from model_hub.management.commands import seed_system_evals as seeder

CALLERS = 20
CODE = "def evaluate(**kwargs):\r\n    return 1.0\r\n"
NORMALIZED_CODE = "def evaluate(**kwargs):\n    return 1.0"
DEFINITIONS = [
    {"name": "code_eval", "config": {"code": CODE}},
    {"name": "blank_code", "config": {"code": "  "}},
    {"name": "no_config"},
]


@pytest.fixture(autouse=True)
def _empty_cache():
    """Start each test cold, and give later tests back what was cached before."""
    previous = instance_module._system_yaml_code_sources_cache
    instance_module._system_yaml_code_sources.cache_clear()
    yield
    instance_module._system_yaml_code_sources_cache = previous


def _expected_sources():
    """Each code with the name of its eval, which chooses how inputs are prepared."""
    earlier = {
        instance_module._normalize_code_source(body): "embedding_similarity"
        for body in EARLIER_BUILTIN_CODE
    }
    return {**earlier, NORMALIZED_CODE: "code_eval"}


def test_concurrent_first_calls_read_the_definitions_once(monkeypatch):
    start = threading.Barrier(CALLERS)
    reads = []

    def slow_read():
        reads.append(threading.get_ident())
        # Long enough for every other caller to find the cache still empty.
        time.sleep(0.2)
        return DEFINITIONS

    def call(_caller):
        start.wait(timeout=10)
        return instance_module._system_yaml_code_sources()

    monkeypatch.setattr(seeder, "load_yaml_evals", slow_read)
    with ThreadPoolExecutor(max_workers=CALLERS) as pool:
        results = list(pool.map(call, range(CALLERS)))

    assert len(reads) == 1
    assert results[0] == _expected_sources()
    assert all(result is results[0] for result in results)


def test_a_read_that_raises_is_not_cached(monkeypatch):
    def unreadable():
        raise OSError("gone")

    monkeypatch.setattr(seeder, "load_yaml_evals", unreadable)
    with pytest.raises(OSError, match="gone"):
        instance_module._system_yaml_code_sources()
    assert instance_module._system_yaml_code_sources_cache is None

    monkeypatch.setattr(seeder, "load_yaml_evals", lambda: DEFINITIONS)
    assert instance_module._system_yaml_code_sources() == _expected_sources()


def test_cache_clear_makes_the_next_call_read_again(monkeypatch):
    reads = []

    def read():
        reads.append(threading.get_ident())
        return DEFINITIONS

    monkeypatch.setattr(seeder, "load_yaml_evals", read)
    first = instance_module._system_yaml_code_sources()
    assert instance_module._system_yaml_code_sources() is first
    assert len(reads) == 1

    instance_module._system_yaml_code_sources.cache_clear()
    assert instance_module._system_yaml_code_sources() == first
    assert len(reads) == 2
