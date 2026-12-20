"""Regression tests ensuring /infer and /embed keep blocking work off the event loop.

Uses the real FastAPI router via httpx.ASGITransport on a single asyncio event loop
with deterministic threading.Event gates (no sleeps for timing assumptions, no real
network I/O or model weight downloads).
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import httpx
import numpy as np
import pytest
from app.servable_models.base import ModelServing
from app.utils import load_model, request_params
from app.utils.request_params import RequestParamsError
from app.v1 import endpoints
from fastapi import FastAPI


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(endpoints.router, prefix="/model")
    return app


def _make_client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def _wait_for_event(event: threading.Event, *, timeout: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while not event.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.005)
    return True


class _StubModel(ModelServing):
    def __init__(
        self,
        *,
        on_preprocess: Any = None,
        on_forward: Any = None,
        result: Any = None,
    ) -> None:
        self._on_preprocess = on_preprocess
        self._on_forward = on_forward
        self._result = result if result is not None else [[0.1, 0.2]]

    def preprocess(self, data: Any) -> Any:
        if self._on_preprocess is not None:
            return self._on_preprocess(data)
        return data

    def forward(self, data: Any) -> Any:
        if self._on_forward is not None:
            return self._on_forward(data)
        return self._result

    def postprocess(self, output: Any) -> Any:
        return output


def test_slow_download_in_preprocess_does_not_stall_concurrent_requests(monkeypatch):
    """A request blocked downloading input in preprocess must not block the event loop.

    Fails on revert: running preprocess directly inside ``async def infer`` stalls
    the single asyncio loop until ``release.wait`` times out, so neither /health nor
    the concurrent fast /infer request runs before slow_task finishes.
    """
    entered = threading.Event()
    release = threading.Event()
    worker_threads: list[int] = []

    def blocking_download(data: Any) -> Any:
        worker_threads.append(threading.get_ident())
        entered.set()
        if not release.wait(timeout=2.0):
            raise RuntimeError("preprocess timed out waiting for event loop progress")
        return data

    slow_image_model = _StubModel(on_preprocess=blocking_download, result=[[0.4, 0.6]])
    fast_text_model = _StubModel(result=[[0.9, 0.1]])

    def fake_get_model(model_name: str, **kwargs: Any) -> ModelServing:
        if model_name == "image_embedding":
            return slow_image_model
        return fast_text_model

    monkeypatch.setattr(endpoints.ModelLoader, "get_model", fake_get_model)
    app = _make_app()

    async def scenario() -> None:
        loop_thread = threading.get_ident()
        async with _make_client(app) as cli:
            slow_payload = {
                "image": "https://example.test/slow.png",
                "input_type": "image",
            }
            slow_task = asyncio.create_task(
                cli.post("/model/v1/infer/image_embedding", json=slow_payload)
            )
            try:
                assert await _wait_for_event(entered), (
                    "slow download blocked the event loop before yielding"
                )
                assert not slow_task.done()

                health_resp = await cli.get("/model/v1/health")
                fast_resp = await cli.post(
                    "/model/v1/infer/text_embedding",
                    json={"text": "concurrent text", "input_type": "text"},
                )

                assert health_resp.status_code == 200
                assert fast_resp.status_code == 200
                assert fast_resp.json()["embeddings"] == [[0.9, 0.1]]
                assert not slow_task.done()
            finally:
                release.set()

            slow_resp = await slow_task
            assert slow_resp.status_code == 200
            assert slow_resp.json()["embeddings"] == [[0.4, 0.6]]
            assert worker_threads == [worker_threads[0]]
            assert worker_threads[0] != loop_thread

    asyncio.run(scenario())


def test_distinct_cold_loads_share_the_last_request_slot(monkeypatch):
    loader = endpoints.ModelLoader
    monkeypatch.setattr(loader, "_models", {"embedding": object()})
    monkeypatch.setattr(loader, "_model_last_used", {})
    monkeypatch.setattr(loader, "_loading_locks", {})
    constructing = threading.Event()
    second_decided = threading.Event()

    def construct(*, model):
        if model == "first":
            constructing.set()
            assert second_decided.wait(10)
        elif model == "second":
            second_decided.set()
        return object()

    constructors = load_model.MODEL_NAME_TO_CLASS_MAPPING
    monkeypatch.setitem(constructors, "huggingface", construct)
    cap = request_params.MAX_REQUEST_INSTANCES
    for i in range(cap - 1):
        loader.get_model("huggingface", model=f"prior-{i}")

    # Keep the first constructor paused until the second either contends
    # for its lock or reaches its own constructor after checking capacity.
    get_lock = loader._get_or_create_lock

    @contextmanager
    def observe_lock(key):
        lock = get_lock(key)
        if not lock.acquire(blocking=False):
            second_decided.set()
            lock.acquire()
        try:
            yield
        finally:
            lock.release()

    monkeypatch.setattr(loader, "_get_or_create_lock", staticmethod(observe_lock))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(loader.get_model, "huggingface", model="first")
        assert constructing.wait(10)
        second = pool.submit(loader.get_model, "huggingface", model="second")
        assert first.result(timeout=10) is not second.result(timeout=10)

    loaded = loader.get_loaded_models()
    assert "embedding" in loaded
    assert sum(map(request_params.is_request_instance, loaded)) == cap
    assert set(loader._model_last_used) == set(loaded) - {"embedding"}


def test_status_takes_one_snapshot_during_publication(monkeypatch):
    class PublishingKey(str):
        def startswith(self, *args, **kwargs):
            # Simulate publication exactly while status inspects the first key.
            models["text_embedding"] = object()
            return super().startswith(*args, **kwargs)

    models: dict[str, object] = {PublishingKey("huggingface#abc"): object()}
    monkeypatch.setattr(endpoints.ModelLoader, "_models", models)
    status = endpoints.ModelLoader.get_model_status()
    assert status["huggingface"]
    assert not status["text_embedding"]
    assert endpoints.ModelLoader.get_model_status()["text_embedding"]


def test_cancelled_caller_does_not_free_an_active_inference_slot(monkeypatch):
    names = ("huggingface", "text_embedding")
    entered = {name: threading.Event() for name in names}
    release = threading.Event()
    loaded = []

    def get_model(model_name, **kwargs):
        loaded.append(model_name)

        def forward(data):
            if model_name in entered:
                entered[model_name].set()
                assert release.wait(10)
            return [0.25]

        return _StubModel(on_forward=forward)

    monkeypatch.setattr(endpoints.ModelLoader, "get_model", get_model)

    async def scenario():
        submitted = []
        queued = asyncio.Event()
        submit = endpoints._infer_pool.submit

        def observe_submit(*args, **kwargs):
            job = submit(*args, **kwargs)
            submitted.append(job)
            if len(submitted) == 3:
                queued.set()
            return job

        monkeypatch.setattr(endpoints._infer_pool, "submit", observe_submit)

        def request(name):
            payload: dict[str, Any] = {"text": "hello"}
            if name == "huggingface":
                payload["model_params"] = {"model": "all-mpnet-base-v2"}
            url = f"/model/v1/infer/{name}"
            return asyncio.create_task(cli.post(url, json=payload))

        async with _make_client(_make_app()) as cli:
            first, second = (request(name) for name in names)
            try:
                for event in entered.values():
                    assert await _wait_for_event(event, timeout=5)
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                guard = endpoints.ModelLoader.request_instance_lock
                if guard.acquire(blocking=False):
                    guard.release()
                    pytest.fail("active request instance became evictable")
                third = request("embedding")
                await asyncio.wait_for(queued.wait(), timeout=5)
                assert not submitted[2].running() and not submitted[2].done()
                assert "embedding" not in loaded
                assert (await cli.get("/model/v1/health")).status_code == 200
            finally:
                release.set()
            assert (await second).status_code == (await third).status_code == 200

    asyncio.run(scenario())


def test_slow_inference_in_forward_does_not_stall_concurrent_requests(monkeypatch):
    """A request blocked in model.forward must not stall health or peer inference.

    Exercises /embed/audio (with its asyncio semaphore) alongside /health and /embed.
    Fails on revert when model.forward runs directly on the event loop.
    """
    entered = threading.Event()
    release = threading.Event()
    worker_threads: list[int] = []

    def blocking_forward(data: Any) -> Any:
        if data == "https://example.test/slow.wav":
            worker_threads.append(threading.get_ident())
            entered.set()
            if not release.wait(timeout=2.0):
                raise RuntimeError("forward timed out waiting for event loop progress")
            return [0.3, 0.7]
        return [0.5, 0.5]

    audio_model = _StubModel(on_forward=blocking_forward)
    text_model = _StubModel(result=np.array([[0.25, 0.75]]))

    def fake_get_model(model_name: str, **kwargs: Any) -> ModelServing:
        if model_name == "audio_embedding":
            return audio_model
        return text_model

    monkeypatch.setattr(endpoints.ModelLoader, "get_model", fake_get_model)
    app = _make_app()

    async def scenario() -> None:
        loop_thread = threading.get_ident()
        async with _make_client(app) as cli:
            slow_task = asyncio.create_task(
                cli.post(
                    "/model/v1/embed/audio",
                    json={"audio": "https://example.test/slow.wav"},
                )
            )
            try:
                assert await _wait_for_event(entered), (
                    "slow inference blocked the event loop before yielding"
                )
                assert not slow_task.done()

                health_resp = await cli.get("/model/v1/health")
                text_resp = await cli.post(
                    "/model/v1/embed",
                    json={"text": "served while audio infers"},
                )
                fast_audio_resp = await cli.post(
                    "/model/v1/embed/audio",
                    json={"audio": "https://example.test/fast.wav"},
                )

                assert health_resp.status_code == 200
                assert text_resp.status_code == 200
                assert text_resp.json()["embeddings"] == [[0.25, 0.75]]
                assert fast_audio_resp.status_code == 200
                assert fast_audio_resp.json()["embeddings"] == [0.5, 0.5]
                assert not slow_task.done()
            finally:
                release.set()

            slow_resp = await slow_task
            assert slow_resp.status_code == 200
            assert slow_resp.json()["embeddings"] == [0.3, 0.7]
            assert worker_threads and worker_threads[0] != loop_thread

    asyncio.run(scenario())


def test_slow_model_load_does_not_stall_concurrent_requests(monkeypatch):
    """Cold model loading inside ModelLoader.get_model also stays off the event loop."""
    entered = threading.Event()
    release = threading.Event()
    loader_threads: list[int] = []
    ready_model = _StubModel(result=[[1.0, 0.0]])

    def slow_get_model(model_name: str, **kwargs: Any) -> ModelServing:
        loader_threads.append(threading.get_ident())
        entered.set()
        if not release.wait(timeout=2.0):
            raise RuntimeError("model load timed out waiting for event loop progress")
        return ready_model

    monkeypatch.setattr(endpoints.ModelLoader, "get_model", slow_get_model)
    app = _make_app()

    async def scenario() -> None:
        loop_thread = threading.get_ident()
        async with _make_client(app) as cli:
            slow_task = asyncio.create_task(
                cli.post(
                    "/model/v1/infer/text_embedding",
                    json={"text": "cold load", "input_type": "text"},
                )
            )
            try:
                assert await _wait_for_event(entered), (
                    "model load blocked the event loop before yielding"
                )
                assert not slow_task.done()

                health_resp = await cli.get("/model/v1/health")
                assert health_resp.status_code == 200
                assert not slow_task.done()
            finally:
                release.set()

            slow_resp = await slow_task
            assert slow_resp.status_code == 200
            assert slow_resp.json()["embeddings"] == [[1.0, 0.0]]
            assert loader_threads and loader_threads[0] != loop_thread

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("stage", "exc", "expected_status"),
    [
        ("load", RequestParamsError("unsupported param"), 422),
        ("load", ValueError("unknown model"), 404),
        ("load", RuntimeError("weights unavailable"), 503),
        ("load_none", None, 503),
        ("preprocess", ValueError("invalid media URL"), 400),
        ("forward", RuntimeError("backend failure"), 500),
    ],
)
def test_offloaded_errors_preserve_http_status_mapping(
    monkeypatch, stage, exc, expected_status
):
    def _raiser(err: Exception) -> Any:
        def _fail(_: Any) -> Any:
            raise err

        return _fail

    def fake_get_model(model_name: str, **kwargs: Any) -> Any:
        if stage == "load":
            raise exc
        if stage == "load_none":
            return None
        if stage == "preprocess":
            return _StubModel(on_preprocess=_raiser(exc))
        return _StubModel(on_forward=_raiser(exc))

    monkeypatch.setattr(endpoints.ModelLoader, "get_model", fake_get_model)
    app = _make_app()

    async def scenario() -> None:
        async with _make_client(app) as cli:
            resp = await cli.post(
                "/model/v1/infer/text_embedding",
                json={"text": "hello", "input_type": "text"},
            )
            assert resp.status_code == expected_status

    asyncio.run(scenario())
