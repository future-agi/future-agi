"""Own a dataset CSV until its ASGI request finishes, even without a response."""

from asyncio import CancelledError
from contextvars import ContextVar
from threading import Event, Lock
from typing import IO

from tfc.utils.asgi_uploads import http_path


class _Download:
    def __init__(self) -> None:
        self.cancelled = Event()
        self._lock = Lock()
        self._output: IO[bytes] | None = None

    def track(self, output: IO[bytes]) -> None:
        # The sync view can still be opening the file when ASGI unwinds.
        with self._lock:
            if not self.cancelled.is_set():
                self._output = output
                return
        output.close()
        raise CancelledError

    def close(self) -> None:
        self.cancelled.set()
        with self._lock:
            output, self._output = self._output, None
        if output is not None:
            output.close()


current_download: ContextVar[_Download | None] = ContextVar(
    "dataset_csv_download", default=None
)


def check_csv_disconnect() -> None:
    download = current_download.get()
    if download is not None and download.cancelled.is_set():
        raise CancelledError


class DatasetCSVDownloads:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not http_path(scope).rstrip("/").endswith("/download_dataset"):
            return await self.app(scope, receive, send)

        download = _Download()
        token = current_download.set(download)

        async def watch_disconnect():
            message = await receive()
            if message["type"] == "http.disconnect":
                # Signal the worker before Django waits for it to finish.
                # Leave any read or write in progress to the worker.
                download.cancelled.set()
            return message

        try:
            await self.app(scope, watch_disconnect, send)
        finally:
            current_download.reset(token)
            # Django may never receive the response to call its close hook.
            download.close()
