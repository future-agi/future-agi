"""Leave a one-shot process without interpreter finalization.

The gRPC and Temporal SDK runtimes start native threads that are not Python
threads and that the app cannot stop. When such a thread is still running at
interpreter finalization, CPython can abort ("Fatal Python error:
PyGILState_Release", exit 134) after the command has finished its work and
printed its result. That turns a successful run into a failed one.

``exit_without_finalization`` takes the usual exit steps by hand and then
leaves through ``os._exit``. The trade-off: ``Py_Finalize`` is skipped, so
anything that relies on teardown alone (a ``__del__`` that flushes, garbage
collection of cycles, unflushed file objects other than stdout/stderr) does
not run. Hooks registered through ``atexit`` or ``weakref.finalize`` still run,
and non-daemon threads are still joined.

Module-level imports are stdlib only, so callers that never configure Django
can use it.
"""

import atexit
import os
import sys
import threading
from typing import NoReturn

# What CPython exits with when flushing stdout or stderr fails at shutdown.
_FLUSH_FAILED = 120


def _flushed(stream) -> bool:
    if stream is None:
        # Started with the stream closed: nothing to flush, as CPython treats it.
        return True
    try:
        stream.flush()
    except (OSError, ValueError):
        # A closed pipe or a full disk; the exit still happens.
        return False
    return True


def exit_without_finalization(code: int = 0) -> NoReturn:
    """Run the normal exit steps, then ``os._exit``.

    Steps: close Django's database connections (only when settings are
    configured; a failure is ignored), join non-daemon threads, run the
    ``atexit`` hooks, flush stdout and stderr, then leave. A failed flush keeps
    a nonzero ``code``; with ``code`` 0 it exits 120, as CPython does, so lost
    output is not reported as success.
    """
    try:
        from django.conf import settings

        if settings.configured:
            from django.db import connections

            connections.close_all()
    except Exception:  # noqa: BLE001, S110 - best-effort disconnect right before os._exit; must never block the exit
        pass
    threading._shutdown()  # type: ignore[attr-defined]  # private CPython API, as register_temporal_schedules
    atexit._run_exitfuncs()
    out_ok = _flushed(sys.stdout)
    err_ok = _flushed(sys.stderr)
    if code == 0 and not (out_ok and err_ok):
        code = _FLUSH_FAILED
    os._exit(code)
