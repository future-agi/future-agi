"""Return freed heap to the OS after each test module on xdist workers.

Many workers each keep their high-water heap otherwise. conftest registers
this plugin only on xdist workers where glibc's ``malloc_trim`` exists.
After a module: a full ``gc.collect()`` when the process grew by _GC_MB since
the last one, then ``malloc_trim(0)``.
"""

import ctypes
import gc
import os
import sys

import pytest

_GC_MB = 150.0
_since_gc = 0.0


def _malloc_trim():
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL("libc.so.6").malloc_trim
    except (OSError, AttributeError):  # not glibc
        return None


_trim = _malloc_trim()


def available() -> bool:
    return _trim is not None


def _rss_mb() -> float:
    with open("/proc/self/statm") as fh:
        pages = int(fh.read().split()[1])
    return pages * os.sysconf("SC_PAGE_SIZE") / 1048576


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> None:
    global _since_gc
    if nextitem is not None and getattr(nextitem, "module", 0) is getattr(
        item, "module", 1
    ):
        return
    collect = not _since_gc or _rss_mb() - _since_gc >= _GC_MB
    if collect:
        gc.collect()
    _trim(0)
    if collect:
        _since_gc = _rss_mb()
