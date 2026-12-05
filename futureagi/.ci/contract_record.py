"""pytest plugin for Backend CI: records the JSON responses tests receive.

The frontend validates every API response against the generated OpenAPI
contract, but only in the browser and only as a console warning. The backend
checks a response only when its view opts into strict validation, and it
checks the serializer input (``response.data``), not the bytes on the wire.
This plugin records what the Django test client actually returned, so the
"API response drift (report)" job can replay each body through the
frontend's own validator (frontend/scripts/contract-drift-replay.mjs).

One JSON line per response whose Content-Type is JSON:

    {"method": "GET", "path": "/accounts/2fa/status/", "status": 200, "body": ...}

``path`` has no query string and ``body`` is ``json.loads(response.content)``.
Nothing about the request is recorded: no request body, header, cookie or
query string. A streaming response is never read (reading it would consume
the stream the test is about to read). A body over MAX_BODY_BYTES, a non-JSON
response and a body that does not decode are counted, not recorded. The
counts go to ``<path stem>.stats.json`` when pytest unconfigures.

The hook wraps ``django.test.Client.request`` and
``django.test.AsyncClient.request``. Every Django test client request goes
through one of them, including DRF's APIClient (its ``request`` calls
``super().request``) and each hop of ``follow=True``. A recording failure
is counted and never raised: the wrapper returns the response, or lets the
test's own exception propagate, exactly as the original call did.

Under pytest-xdist each worker appends to its own file (``.gw0`` etc. before
the suffix), so lines never interleave.

    PYTHONPATH=.ci pytest -p contract_record --ci-contract-record=responses.jsonl ...

This module imports neither pytest nor Django at import time, so its unit
tests (test_contract_record.py) run in the plan job's bare python3.
"""

import functools
import json
import os
import re
import threading

# A larger body is counted, not recorded: the artifact stays small and one
# huge export response cannot slow a shard.
MAX_BODY_BYTES = 256 * 1024
# Per process. Past this the recorder counts and drops further responses.
MAX_FILE_BYTES = 256 * 1024 * 1024
# The frontend's own test (openapi-contract.js JSON_CONTENT_TYPE_RE).
JSON_CONTENT_TYPE = re.compile(r"application/json|\+json", re.IGNORECASE)
WRAPPED_MARK = "_ci_contract_record_original"
STAT_KEYS = (
    "recorded",
    "not_json",
    "streaming",
    "too_large",
    "decode_errors",
    "unserializable",
    "file_cap",
    "errors",
)


def worker_path(path, worker):
    """The file this process appends to: one per pytest-xdist worker."""
    if not worker:
        return path
    root, ext = os.path.splitext(path)
    return f"{root}.{worker}{ext}"


def stats_path(path):
    root, _ = os.path.splitext(path)
    return root + ".stats.json"


def request_line(request, response):
    """(METHOD, path without query) of a test client call, or (None, None).

    The sync client passes WSGI keys (REQUEST_METHOD, PATH_INFO), the async
    client ASGI scope keys (method, path). Both clients also attach the
    request they built to the response; it is the fallback.
    """
    method = request.get("REQUEST_METHOD") or request.get("method")
    path = request.get("PATH_INFO") or request.get("path")
    if not method or not path:
        built = getattr(response, "wsgi_request", None) or getattr(
            response, "asgi_request", None
        )
        if built is not None:
            method = method or getattr(built, "method", None)
            path = path or getattr(built, "path", None)
    if not method or not path:
        return None, None
    if isinstance(method, bytes):
        method = method.decode("latin-1")
    if isinstance(path, bytes):
        path = path.decode("latin-1")
    return str(method).upper(), str(path).split("?", 1)[0]


def content_type(response):
    headers = getattr(response, "headers", None)
    if headers is not None:
        return headers.get("Content-Type") or ""
    return response.get("Content-Type") or ""


class Recorder:
    def __init__(
        self, path, *, max_body_bytes=MAX_BODY_BYTES, max_file_bytes=MAX_FILE_BYTES
    ):
        self.path = path
        self.max_body_bytes = max_body_bytes
        self.max_file_bytes = max_file_bytes
        self.stats = dict.fromkeys(STAT_KEYS, 0)
        self.lock = threading.Lock()
        self.file = None
        self.written = 0
        self.disabled = False
        self.closed = False

    def observe(self, request, response):
        """Record one response if it is JSON. Never raises."""
        try:
            with self.lock:
                self._observe(request, response)
        except Exception:
            self.stats["errors"] += 1

    def _observe(self, request, response):
        if self.closed or self.disabled:
            return
        # Before any other attribute: StreamingHttpResponse.content raises,
        # and its iterator belongs to the test.
        if getattr(response, "streaming", False):
            self.stats["streaming"] += 1
            return
        if not JSON_CONTENT_TYPE.search(content_type(response)):
            self.stats["not_json"] += 1
            return
        content = response.content
        if len(content) > self.max_body_bytes:
            self.stats["too_large"] += 1
            return
        try:
            body = json.loads(content)
        except ValueError:  # JSONDecodeError and UnicodeDecodeError
            self.stats["decode_errors"] += 1
            return
        method, path = request_line(request, response)
        if method is None:
            self.stats["errors"] += 1
            return
        try:
            line = json.dumps(
                {
                    "method": method,
                    "path": path,
                    "status": int(response.status_code),
                    "body": body,
                },
                allow_nan=False,
                separators=(",", ":"),
            )
        except ValueError:  # NaN/Infinity: JSON.parse in the browser rejects it
            self.stats["unserializable"] += 1
            return
        data = (line + "\n").encode("ascii")
        if self.written + len(data) > self.max_file_bytes:
            self.stats["file_cap"] += 1
            return
        if self.file is None:
            try:
                directory = os.path.dirname(self.path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                self.file = open(self.path, "ab")
            except OSError:
                self.disabled = True
                self.stats["errors"] += 1
                return
        try:
            self.file.write(data)
        except OSError:
            self.disabled = True
            self.stats["errors"] += 1
            return
        self.written += len(data)
        self.stats["recorded"] += 1

    def flush(self):
        try:
            with self.lock:
                if self.file is not None:
                    self.file.flush()
        except Exception:
            self.stats["errors"] += 1

    def close(self):
        """Close the records and write the counts once. Never raises."""
        try:
            with self.lock:
                if self.closed:
                    return
                self.closed = True
                if self.file is not None:
                    try:
                        self.file.close()
                    except OSError:
                        self.stats["errors"] += 1
                    self.file = None
                directory = os.path.dirname(self.path)
                if directory:
                    os.makedirs(directory, exist_ok=True)
                with open(stats_path(self.path), "w", encoding="utf-8") as out:
                    json.dump(
                        {
                            "records": os.path.basename(self.path),
                            "max_body_bytes": self.max_body_bytes,
                            "max_file_bytes": self.max_file_bytes,
                            **self.stats,
                        },
                        out,
                        sort_keys=True,
                    )
                    out.write("\n")
        except Exception:
            pass


def wrap_sync(cls, recorder):
    """Wrap cls.request so every response passes through recorder.observe."""
    original = cls.__dict__["request"]

    @functools.wraps(original)
    def request(self, *args, **kwargs):
        response = original(self, *args, **kwargs)
        recorder.observe(kwargs, response)
        return response

    setattr(request, WRAPPED_MARK, original)
    cls.request = request
    return lambda: setattr(cls, "request", original)


def wrap_async(cls, recorder):
    original = cls.__dict__["request"]

    @functools.wraps(original)
    async def request(self, *args, **kwargs):
        response = await original(self, *args, **kwargs)
        recorder.observe(kwargs, response)
        return response

    setattr(request, WRAPPED_MARK, original)
    cls.request = request
    return lambda: setattr(cls, "request", original)


def install(recorder):
    """Wrap Django's test clients; returns the restore callables."""
    from django.test import client

    restores = []
    for cls, wrap in ((client.Client, wrap_sync), (client.AsyncClient, wrap_async)):
        current = cls.__dict__.get("request")
        if current is None or hasattr(current, WRAPPED_MARK):
            continue
        restores.append(wrap(cls, recorder))
    return restores


class RecordingSession:
    def __init__(self, recorder):
        self.recorder = recorder
        self.restores = []

    def pytest_sessionstart(self, session):
        # After pytest-django has configured Django (it does so while the
        # initial conftests load), before any test runs.
        try:
            self.restores = install(self.recorder)
        except Exception:
            self.recorder.stats["errors"] += 1

    def pytest_sessionfinish(self, session, exitstatus):
        self.recorder.flush()

    def pytest_unconfigure(self, config):
        for restore in reversed(self.restores):
            try:
                restore()
            except Exception:
                self.recorder.stats["errors"] += 1
        self.restores = []
        self.recorder.close()


def pytest_addoption(parser):
    # Belongs to this invocation, not to child pytest processes a test starts.
    parser.addoption(
        "--ci-contract-record",
        metavar="PATH",
        help="append each JSON test-client response to PATH (JSON lines)",
    )


def pytest_configure(config):
    path = config.getoption("--ci-contract-record")
    if not path:
        return
    recorder = Recorder(worker_path(path, os.environ.get("PYTEST_XDIST_WORKER", "")))
    config.pluginmanager.register(RecordingSession(recorder), "ci-contract-record")
