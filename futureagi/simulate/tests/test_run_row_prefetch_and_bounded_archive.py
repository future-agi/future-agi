"""Behavioral tests for dataset row/cell bulk prefetching and bounded archive compression."""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def test_prefetch_row_data_batches_queries_and_reuses_cached_rows() -> None:
    from simulate.services.test_executor import TestExecutor

    row_qs = MagicMock()
    row_qs.values_list.return_value = [("r1", "ds-1"), ("r2", "ds-1")]
    cell_qs = MagicMock()
    cell_qs.select_related.return_value.values_list.return_value = [
        ("r1", "question", "hello"),
        ("r1", "tone", "brief"),
        ("r2", "question", "world"),
    ]

    mock_row_model = MagicMock()
    mock_row_model.objects.filter.return_value = row_qs
    mock_cell_model = MagicMock()
    mock_cell_model.objects.filter.return_value = cell_qs

    executor = TestExecutor.__new__(TestExecutor)
    executor._generate_dynamic_prompt = MagicMock(
        side_effect=lambda base, data, _ver, _ct: f"{base}:{data.get('question', '')}"
    )

    with (
        patch("simulate.services.test_executor.Row", mock_row_model),
        patch("simulate.services.test_executor.Cell", mock_cell_model),
    ):
        prefetched = executor.prefetch_row_data(["r1", "r2", "r1", "r2"])
        assert mock_row_model.objects.filter.call_count == 1
        assert mock_cell_model.objects.filter.call_count == 1
        cell_qs.select_related.assert_called_once_with("column")

        # Repeated calls for the same row_id across trials hit zero extra DB queries
        out1 = executor._get_row_data_and_generate_prompt(
            "r1", "Prompt", None, prefetched_rows=prefetched
        )
        out2 = executor._get_row_data_and_generate_prompt(
            "r1", "Prompt", None, prefetched_rows=prefetched
        )
        out3 = executor._get_row_data_and_generate_prompt(
            "r2", "Prompt", None, prefetched_rows=prefetched
        )

    assert mock_row_model.objects.get.call_count == 0
    assert out1 == {
        "row_data": {"question": "hello", "tone": "brief"},
        "dynamic_prompt": "Prompt:hello",
        "row_id": "r1",
        "dataset_id": "ds-1",
    }
    assert out2["row_data"] == {"question": "hello", "tone": "brief"}
    assert out3["dynamic_prompt"] == "Prompt:world"
    assert out3["dataset_id"] == "ds-1"


def test_single_row_fallback_uses_select_related_column_and_dataset_id() -> None:
    from simulate.services.test_executor import TestExecutor

    fake_row = SimpleNamespace(id="r9", dataset_id="ds-9")
    fake_cell = SimpleNamespace(column=SimpleNamespace(name="city"), value="NYC")

    mock_row_model = MagicMock()
    mock_row_model.objects.only.return_value.get.return_value = fake_row
    mock_cell_model = MagicMock()
    mock_cell_model.objects.filter.return_value.select_related.return_value = [
        fake_cell
    ]

    executor = TestExecutor.__new__(TestExecutor)
    executor._generate_dynamic_prompt = MagicMock(return_value="Prompt:NYC")

    with (
        patch("simulate.services.test_executor.Row", mock_row_model),
        patch("simulate.services.test_executor.Cell", mock_cell_model),
    ):
        result = executor._get_row_data_and_generate_prompt("r9", "Prompt", None)

    mock_row_model.objects.only.assert_called_once_with("id", "dataset_id")
    mock_cell_model.objects.filter.return_value.select_related.assert_called_once_with(
        "column"
    )
    assert result["row_data"] == {"city": "NYC"}
    assert result["dataset_id"] == "ds-9"


def test_bounded_write_stream_aborts_immediately_at_limit() -> None:
    from simulate.services.hosted_harness_gateway import (
        _ArchiveSizeLimitExceeded,
        _BoundedWriteStream,
    )

    buf = io.BytesIO()
    stream = _BoundedWriteStream(buf, max_bytes=10)
    assert stream.write(b"123456") == 6
    assert stream.tell() == 6
    with pytest.raises(_ArchiveSizeLimitExceeded):
        stream.write(b"78901")
    # Oversized chunk was rejected before being buffered
    assert buf.getvalue() == b"123456"


def test_build_bounded_checkout_archive_aborts_oversized_repo_with_413(
    tmp_path: Path,
) -> None:
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessError,
        _build_bounded_checkout_archive,
    )

    checkout = tmp_path / "source"
    checkout.mkdir()
    # Write incompressible random bytes exceeding the 1 KiB test cap
    (checkout / "blob.bin").write_bytes(os.urandom(8192))

    with pytest.raises(HostedHarnessError) as exc_info:
        _build_bounded_checkout_archive(
            checkout, max_bytes=1024, temp_dir=str(tmp_path)
        )
    assert exc_info.value.code == "source_archive_too_large"
    assert exc_info.value.status_code == 413


def test_build_bounded_checkout_archive_succeeds_within_limit(tmp_path: Path) -> None:
    from simulate.services.hosted_harness_gateway import (
        _build_bounded_checkout_archive,
    )

    checkout = tmp_path / "source"
    checkout.mkdir()
    (checkout / "agent.py").write_text("print('ok')\n", encoding="utf-8")

    body, counts = _build_bounded_checkout_archive(
        checkout, max_bytes=64 * 1024, temp_dir=str(tmp_path)
    )
    assert len(body) <= 64 * 1024
    assert counts.files >= 1
    with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
        names = tar.getnames()
    assert "source/agent.py" in names
