"""Regression tests for ClickHouse v2 ``get_reader`` monkeypatch isolation.

When a test patches ``tracer.services.clickhouse.v2.get_reader`` before a
module with top-level ``from tracer.services.clickhouse.v2 import get_reader``
(such as ``tracer.views.dataset`` via Django URLconf) is first imported on an
xdist worker, the newly imported module must not remain stuck on the fake once
the patch exits.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

import tracer.services.clickhouse.v2 as ch_v2
from tfc.tests import ch_v2_reader_isolation


def _import_dynamic_consumer(name: str, monkeypatch: pytest.MonkeyPatch):
    """Execute a fresh module importing ``get_reader`` from ``ch_v2``."""
    module = types.ModuleType(name)
    exec("from tracer.services.clickhouse.v2 import get_reader\n", module.__dict__)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_pytest_ini_loads_ch_v2_reader_isolation_plugin(
    request: pytest.FixtureRequest,
) -> None:
    """Default pytest configuration activates the leak-isolation plugin."""
    assert (
        request.config.pluginmanager.get_plugin("tfc.tests.ch_v2_reader_isolation")
        is ch_v2_reader_isolation
    )
    assert isinstance(ch_v2, ch_v2_reader_isolation._TrackedChV2Module)


def test_lazy_import_during_monkeypatch_is_repaired_on_undo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A module imported while ``v2.get_reader`` is patched restores cleanly."""
    real_get_reader = ch_v2.get_reader

    class _FakeReader:
        pass

    inner = pytest.MonkeyPatch()
    mod_name = "_test_lazy_dataset_consumer_monkeypatch"
    try:
        inner.setattr("tracer.services.clickhouse.v2.get_reader", _FakeReader)
        consumer = _import_dynamic_consumer(mod_name, monkeypatch)
        assert consumer.get_reader is _FakeReader
    finally:
        inner.undo()

    assert ch_v2.get_reader is real_get_reader
    assert consumer.get_reader is real_get_reader


def test_nested_mock_patches_repair_all_lazily_imported_consumers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nested patches keep outer fakes intact until the outermost restore."""
    real_get_reader = ch_v2.get_reader
    outer_fake = mock.Mock(name="outer_fake")
    inner_fake = mock.Mock(name="inner_fake")

    with mock.patch("tracer.services.clickhouse.v2.get_reader", outer_fake):
        outer_consumer = _import_dynamic_consumer(
            "_test_lazy_consumer_outer", monkeypatch
        )
        assert outer_consumer.get_reader is outer_fake

        with mock.patch("tracer.services.clickhouse.v2.get_reader", inner_fake):
            inner_consumer = _import_dynamic_consumer(
                "_test_lazy_consumer_inner", monkeypatch
            )
            assert inner_consumer.get_reader is inner_fake

        # Inner exited back to outer_fake; outermost patch is still active.
        assert ch_v2.get_reader is outer_fake
        assert outer_consumer.get_reader is outer_fake

    assert ch_v2.get_reader is real_get_reader
    assert outer_consumer.get_reader is real_get_reader
    assert inner_consumer.get_reader is real_get_reader


def test_unrelated_get_reader_bindings_and_direct_module_patches_are_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tracker rebinds only exact leaked fakes, never unrelated symbols."""
    real_get_reader = ch_v2.get_reader

    def _own_get_reader():
        return "own"

    preexisting = types.ModuleType("_test_preexisting_consumer")
    preexisting.get_reader = real_get_reader
    monkeypatch.setitem(sys.modules, preexisting.__name__, preexisting)

    direct_fake = mock.Mock(name="direct_fake")
    v2_fake = mock.Mock(name="v2_fake")

    with mock.patch.object(preexisting, "get_reader", direct_fake):
        with mock.patch("tracer.services.clickhouse.v2.get_reader", v2_fake):
            unrelated = types.ModuleType("_test_unrelated_get_reader_mod")
            unrelated.get_reader = _own_get_reader
            monkeypatch.setitem(sys.modules, unrelated.__name__, unrelated)
        # Restoring v2.get_reader must preserve both unrelated.get_reader and
        # the direct per-module patch on preexisting.
        assert unrelated.get_reader is _own_get_reader
        assert preexisting.get_reader is direct_fake

    assert preexisting.get_reader is real_get_reader


def test_real_dataset_view_imported_under_patched_v2_does_not_leak() -> None:
    """End-to-end check on real ``tracer.views.dataset`` in a fresh Python process."""
    futureagi_dir = Path(__file__).resolve().parents[2]
    probe = """
import os, sys, django
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
django.setup()

from tfc.tests import ch_v2_reader_isolation
ch_v2_reader_isolation.install()

import tracer.services.clickhouse.v2 as ch_v2
real = ch_v2.get_reader
assert "tracer.views.dataset" not in sys.modules

class _Reader:
    pass

with mock.patch("tracer.services.clickhouse.v2.get_reader", _Reader):
    import tracer.views.dataset as dataset_views
    assert dataset_views.get_reader is _Reader

assert ch_v2.get_reader is real
assert dataset_views.get_reader is real
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(futureagi_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"fresh-process probe failed (rc={result.returncode}):\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )
