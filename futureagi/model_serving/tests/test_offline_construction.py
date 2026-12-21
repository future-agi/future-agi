"""Check construction boundaries with the actual Hub session cache and flags."""

import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from huggingface_hub import constants
from huggingface_hub.utils import _http
from transformers.utils import hub


@pytest.fixture
def wrapper(monkeypatch):
    for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", False)
    # The Hub and Transformers implementations are real; no model is needed
    # to observe the state at the boundary of its constructor.
    with patch.dict(
        sys.modules,
        {
            "sentence_transformers": SimpleNamespace(SentenceTransformer=object),
            "structlog": Mock(),
            "openai": Mock(),
        },
    ):
        return runpy.run_module("app.servable_models.external_models")[
            "HuggingFaceEmbeddingModel"
        ]


def stage(monkeypatch, wrapper, tmp_path, check, load):
    namespace = wrapper.__init__.__globals__
    monkeypatch.setitem(namespace, "_checked_hub_files", check)
    monkeypatch.setitem(
        namespace, "_fetch_files", lambda *args: TemporaryDirectory(dir=tmp_path)
    )
    monkeypatch.setitem(namespace, "_BuiltInModulesOnly", load)


@pytest.mark.parametrize("prior_hub", [False, True])
def test_failed_construction_restores_offline_state(
    wrapper, monkeypatch, tmp_path, prior_hub
):
    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", prior_hub)
    previous_factory = _http._GLOBAL_CLIENT_FACTORY
    custom_factory = _http.httpx2.Client
    _http.set_client_factory(custom_factory)
    try:

        def checked(name):
            # Prime the client cache during the counted phase with the custom factory.
            assert _http._GLOBAL_CLIENT_FACTORY is custom_factory
            assert (
                _http.hf_request_event_hook
                not in _http.get_session().event_hooks.get("request", [])
            )
            return name, "abc", [], frozenset()

        def fail(*args, **kwargs):
            assert constants.HF_HUB_OFFLINE and hub.is_offline_mode()
            assert _http._GLOBAL_CLIENT_FACTORY is _http.default_client_factory
            with pytest.raises(_http.OfflineModeIsEnabled):
                _http.get_session().get("https://huggingface.co")
            raise RuntimeError("constructor failed")

        stage(monkeypatch, wrapper, tmp_path, checked, fail)
        with pytest.raises(RuntimeError, match="constructor failed"):
            wrapper("org/first")
        assert constants.HF_HUB_OFFLINE is prior_hub
        assert hub.is_offline_mode() is prior_hub
        assert _http._GLOBAL_CLIENT_FACTORY is custom_factory
        assert _http.hf_request_event_hook not in _http.get_session().event_hooks.get(
            "request", []
        )
        assert not list(tmp_path.iterdir())
    finally:
        _http.set_client_factory(previous_factory)


@pytest.mark.parametrize("hold_phase", ["fetch", "load"])
def test_counted_phase_and_load_share_a_lock(
    wrapper, monkeypatch, tmp_path, hold_phase
):
    first_entered, release_first, second_started, second_counting = (
        Event() for _ in range(4)
    )
    phases = []

    def hold():
        first_entered.set()
        assert release_first.wait(10), "timed out waiting for release"

    def checked(name):
        phases.append(("fetch", name, constants.HF_HUB_OFFLINE, hub.is_offline_mode()))
        if name == "org/second":
            second_counting.set()
        elif hold_phase == "fetch":
            hold()
        return name, "abc", [], frozenset()

    def load(*args, **kwargs):
        phases.append(("load", None, constants.HF_HUB_OFFLINE, hub.is_offline_mode()))
        if hold_phase == "load" and not first_entered.is_set():
            hold()
        return SimpleNamespace()

    stage(monkeypatch, wrapper, tmp_path, checked, load)

    def second():
        second_started.set()
        return wrapper("org/second")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(wrapper, "org/first")
        try:
            assert first_entered.wait(10)
            other = pool.submit(second)
            assert second_started.wait(10)
            assert not second_counting.wait(0.2), (
                "second load entered the counted phase early"
            )
        finally:
            release_first.set()
        first.result(timeout=10)
        other.result(timeout=10)
    assert phases == [
        ("fetch", "org/first", False, False),
        ("load", None, True, True),
        ("fetch", "org/second", False, False),
        ("load", None, True, True),
    ]
