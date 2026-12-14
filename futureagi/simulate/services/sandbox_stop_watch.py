from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import structlog
from django.db import connections

logger = structlog.get_logger(__name__)

CHECK_INTERVAL_SECONDS = 10.0


@contextmanager
def stop_when_unwanted(
    provider: Any,
    sandbox: Any,
    still_wanted: Callable[[], bool] | None,
) -> Iterator[threading.Event]:
    stopped = threading.Event()
    if still_wanted is None:
        yield stopped
        return
    done = threading.Event()
    interval = CHECK_INTERVAL_SECONDS

    def watch() -> None:
        try:
            while not done.wait(interval):
                try:
                    if still_wanted():
                        continue
                except Exception:  # noqa: BLE001 - the next check tries again
                    logger.warning(
                        "sandbox_stop_check_failed",
                        sandbox=str(sandbox.id),
                        exc_info=True,
                    )
                    continue
                stopped.set()
                try:
                    provider.delete(sandbox, timeout=120, wait=False)
                except Exception:  # noqa: BLE001 - the owner deletes it on the way out
                    logger.warning(
                        "sandbox_stop_delete_failed",
                        sandbox=str(sandbox.id),
                        exc_info=True,
                    )
                logger.info("sandbox_stopped_unwanted", sandbox=str(sandbox.id))
                return
        finally:
            connections.close_all()

    watcher = threading.Thread(
        target=watch, name=f"sandbox-stop-{sandbox.id}", daemon=True
    )
    watcher.start()
    try:
        yield stopped
    finally:
        done.set()
