"""A patched ``span_reader.get_reader`` never stays behind in a module that was
first imported while it was patched (``tfc.tests.trajectdb_reader_isolation``).

Without that, the first test on an xdist worker that patches the reader and
loads the URL conf leaves ``tracer.views.dataset`` with the fake for good.
"""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

from tfc.tests import trajectdb_reader_isolation
from tracer.services.trajectdb import span_reader

READER = "tracer.services.trajectdb.span_reader.get_reader"


def _import_consumer(name: str, monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """A fresh module with ``get_reader`` imported at its top."""
    module = types.ModuleType(name)
    exec(
        "from tracer.services.trajectdb.span_reader import get_reader\n",
        module.__dict__,
    )
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_pytest_ini_loads_the_plugin(request: pytest.FixtureRequest) -> None:
    plugin = request.config.pluginmanager.get_plugin(
        "tfc.tests.trajectdb_reader_isolation"
    )
    assert plugin is trajectdb_reader_isolation
    assert isinstance(span_reader, trajectdb_reader_isolation._TrackedReaderModule)


def test_a_module_imported_during_a_monkeypatch_gets_the_reader_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = span_reader.get_reader
    fake = object()
    inner = pytest.MonkeyPatch()
    try:
        inner.setattr(READER, fake)
        consumer = _import_consumer("_test_lazy_consumer", monkeypatch)
        assert consumer.get_reader is fake
    finally:
        inner.undo()

    assert span_reader.get_reader is real
    assert consumer.get_reader is real


def test_nested_patches_are_undone_with_the_outermost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = span_reader.get_reader
    with mock.patch(READER, mock.Mock(name="outer")) as outer_fake:
        outer = _import_consumer("_test_lazy_consumer_outer", monkeypatch)
        with mock.patch(READER, mock.Mock(name="inner")) as inner_fake:
            inner = _import_consumer("_test_lazy_consumer_inner", monkeypatch)
            assert inner.get_reader is inner_fake
        assert span_reader.get_reader is outer_fake
        assert outer.get_reader is outer_fake

    assert span_reader.get_reader is real
    assert outer.get_reader is real
    assert inner.get_reader is real


def test_other_get_readers_and_patches_of_a_module_itself_are_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = span_reader.get_reader
    earlier = types.ModuleType("_test_earlier_consumer")
    earlier.get_reader = real
    monkeypatch.setitem(sys.modules, earlier.__name__, earlier)

    with mock.patch.object(earlier, "get_reader", mock.Mock(name="direct")) as direct:
        with mock.patch(READER, mock.Mock(name="reader")):
            unrelated = types.ModuleType("_test_unrelated_get_reader")
            unrelated.get_reader = own = object()
            monkeypatch.setitem(sys.modules, unrelated.__name__, unrelated)
        assert unrelated.get_reader is own
        assert earlier.get_reader is direct

    assert earlier.get_reader is real


def test_the_dataset_views_imported_under_a_patch_do_not_keep_it() -> None:
    probe = f"""
import os, sys
from unittest import mock

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
django.setup()

from tfc.tests import trajectdb_reader_isolation
from tracer.services.trajectdb import span_reader

trajectdb_reader_isolation.install()
real = span_reader.get_reader
assert "tracer.views.dataset" not in sys.modules

with mock.patch("{READER}") as fake:
    import tracer.views.dataset as dataset_views
    assert dataset_views.get_reader is fake

assert span_reader.get_reader is real
assert dataset_views.get_reader is real
"""
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-3000:]
