"""The spans of a copy, converted in several processes.

Decoding, converting and encoding a span is work for one CPU, and the threads of
one Python process share one. So the days of the projects are cut into parts and
given to processes. A process reads ClickHouse, and writes TrajectDB or files of
its own, over its own connections. It never opens the journal or the quarantine
list: what it would write there it gives back, and the one process that holds
the migration lock writes it.
"""

from __future__ import annotations

import io
import json
import math
import multiprocessing
import os
import pathlib
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from .adapters import AdapterError, ClickHouseSource, Loader, TrajectDBTarget, batches, encoded
from .content import item_reader
from .engine import Copier, MigrationError, Superseded, Table, Unit, converted_span_parts, read_spans, span_ids
from .journal import StateJournal
from .quarantine import DEFAULT_LIMIT, Quarantine, reason_of, span_identity
from .restore_rows import clickhouse_time
from .rows import SEARCH_INDEX_TABLE, SPAN_COLUMNS, epoch_ns, mark_indexed, search_index_row, shard_span_row
from .tables import SPANS

# Spans and estimated uncompressed bytes of one part / staged bulk file.
# Keeping each ClickHouse read slice byte-bounded prevents 1 MB/span days from
# OOMing ClickHouse at tens of GB while still keeping normal days unsplit.
PART_ROWS = 100_000
PART_BYTES = 256 * 1024 * 1024
FILE_BYTES = 512 * 1024 * 1024
MAX_PROCESSES = 64
_DAY_SECONDS = 86_400
_HOUR_SECONDS = 3_600


def process_count(asked: str | int) -> int:
    """``auto`` is one for each CPU this process may use, at most 16."""
    if str(asked).strip().lower() == "auto":
        try:
            cpus = len(os.sched_getaffinity(0))
        except AttributeError:  # Not on every system.
            cpus = os.cpu_count() or 1
        return max(1, min(cpus, 16))
    try:
        count = int(asked)
    except ValueError:
        raise ValueError("--processes takes a number or auto") from None
    if not 1 <= count <= MAX_PROCESSES:
        raise ValueError(f"--processes must be from 1 to {MAX_PROCESSES}")
    return count


@dataclass(frozen=True)
class Part(Unit):
    """One stretch of a unit's day (either ``at/of`` equal slices or explicit
    ``[start_s, end_s)`` second offsets). Its name is the unit's."""

    at: int = 0
    of: int = 1
    start_s: int | None = None
    end_s: int | None = None

    @property
    def _whole_day(self) -> bool:
        if self.start_s is not None and self.end_s is not None:
            return self.start_s <= 0 and self.end_s >= _DAY_SECONDS
        return self.of == 1

    def _edges(self) -> tuple[int, int]:
        start = epoch_ns(self.day)
        if self.start_s is not None and self.end_s is not None:
            return start + self.start_s * 10**9, start + self.end_s * 10**9
        return start + _DAY_SECONDS * self.at // self.of * 10**9, start + _DAY_SECONDS * (self.at + 1) // self.of * 10**9

    def source_where(self) -> str:
        first, end = self._edges()
        return super().source_where() + ("" if self._whole_day else f" AND start_time >= '{clickhouse_time(first)}' AND start_time < '{clickhouse_time(end)}'")

    def target_where(self) -> str:
        first, end = self._edges()
        return super().target_where() + ("" if self._whole_day else f" AND start_ns >= {first} AND start_ns < {end}")


def parts_of(
    unit: Unit, rows: int, part_rows: int = PART_ROWS, *, byte_size: int = 0, part_bytes: int = PART_BYTES
) -> list[Part]:
    by_rows = math.ceil(rows / part_rows) if part_rows > 0 else 1
    by_bytes = math.ceil(byte_size / part_bytes) if byte_size > 0 and part_bytes > 0 else 1
    of = min(max(by_rows, by_bytes, 1), _DAY_SECONDS)
    return [Part(unit.project, unit.day, at, of) for at in range(of)]


def parts_of_hours(
    unit: Unit,
    hours: Mapping[int, tuple[int, int]],
    *,
    part_rows: int = PART_ROWS,
    part_bytes: int = PART_BYTES,
) -> list[tuple[Part, int, int]]:
    """Split a heavy day into contiguous ``[0, 86400)`` parts using per-hour
    ``(rows, bytes)`` estimates so single-hour spikes never OOM ClickHouse and
    empty/light hours coalesce into minimal queries."""
    slices: list[tuple[int, int, int, int]] = []
    acc_start: int | None = None
    acc_rows = acc_bytes = 0

    for hour in range(24):
        h_start = hour * _HOUR_SECONDS
        h_end = h_start + _HOUR_SECONDS
        h_rows, h_bytes = hours.get(hour, (0, 0))
        hot = (part_rows > 0 and h_rows > part_rows) or (part_bytes > 0 and h_bytes > part_bytes)
        if hot:
            if acc_start is not None:
                slices.append((acc_start, h_start, acc_rows, acc_bytes))
                acc_start = None
                acc_rows = acc_bytes = 0
            by_rows = math.ceil(h_rows / part_rows) if part_rows > 0 else 1
            by_bytes = math.ceil(h_bytes / part_bytes) if h_bytes > 0 and part_bytes > 0 else 1
            k = min(max(by_rows, by_bytes, 1), _HOUR_SECONDS)
            per_rows = max(math.ceil(h_rows / k), 1) if h_rows else 0
            per_bytes = max(math.ceil(h_bytes / k), 1) if h_bytes else 0
            for idx in range(k):
                s0 = h_start + _HOUR_SECONDS * idx // k
                s1 = h_start + _HOUR_SECONDS * (idx + 1) // k
                slices.append((s0, s1, per_rows, per_bytes))
        else:
            if acc_start is None:
                acc_start, acc_rows, acc_bytes = h_start, h_rows, h_bytes
            elif (
                (part_rows <= 0 or acc_rows + h_rows <= part_rows)
                and (part_bytes <= 0 or acc_bytes + h_bytes <= part_bytes)
            ):
                acc_rows += h_rows
                acc_bytes += h_bytes
            else:
                slices.append((acc_start, h_start, acc_rows, acc_bytes))
                acc_start, acc_rows, acc_bytes = h_start, h_rows, h_bytes

    if acc_start is not None:
        slices.append((acc_start, _DAY_SECONDS, acc_rows, acc_bytes))

    if len(slices) <= 1:
        total_rows = slices[0][2] if slices else 0
        total_bytes = slices[0][3] if slices else 0
        return [(Part(unit.project, unit.day, 0, 1), total_rows, total_bytes)]

    total = len(slices)
    return [
        (Part(unit.project, unit.day, idx, total, s0, s1), r_est, b_est)
        for idx, (s0, s1, r_est, b_est) in enumerate(slices)
    ]


@dataclass(frozen=True)
class Work:
    """What every process is given once, when it starts."""

    source: ClickHouseSource
    table: Table
    superseded: Superseded | None = None
    target: TrajectDBTarget | None = None
    batch_rows: int = 2000
    occupied: tuple[str, ...] = ()
    max_quarantine_rows: int = DEFAULT_LIMIT
    # For ``bulk``: where the files go, and the row/byte ceilings per file.
    stage: str = ""
    file_rows: int = 500_000
    file_bytes: int = FILE_BYTES
    has_search_index: bool = False
    compress: str = "none"
    verify_plan: Any = None
    verify_sources: Mapping[str, Table] | None = None
    verify_targets: Mapping[str, Table] | None = None
    verify_sample: int = 10_000
    verify_page: int = 500
    verify_workers: int = 1
    verify_known_spans: tuple[str, ...] = ()
    verify_known_table: tuple[str, ...] = ()
    # For large non-span table partitions.
    table_spec_source: str = ""
    table_target: Table | None = None
    table_empty: bool = False
    table_stamps: tuple[int, ...] = ()
    table_stamp: int = 0


@dataclass
class Done:
    """What one process has to say of one task."""

    rows: int = 0
    tombstones: int = 0
    table_read: int = 0
    table_same_key: int = 0
    files: list[str] = field(default_factory=list)
    search_index_files: list[str] = field(default_factory=list)
    search_index_rows: int = 0
    search_index_file: str = ""
    search_index_offset: int = 0
    verify_levels: dict[str, Any] = field(default_factory=dict)
    verify_compared: dict[str, int] = field(default_factory=dict)
    verify_drifted: list[str] = field(default_factory=list)
    verify_aside: list[dict[str, Any]] = field(default_factory=list)
    verify_table_read: int = 0
    verify_table_wrong: int = 0
    verify_table_aside: int = 0
    verify_table_unreadable: int = 0
    verify_table_same_key: int = 0
    # (identity, ids, reason, unit) of each span that was set aside.
    aside: list[tuple[str, dict[str, Any], str, str]] = field(default_factory=list)
    # Only a task that came to its end is done. One that was stopped on the way
    # has no error of its own, and its rows are not all there.
    finished: bool = False
    error: str = ""


class Halted(MigrationError):
    """Another part of the run failed, or the run itself is gone."""


_work: Work | None = None
_halt: Any = None


def _start(work: Work, halt: Any) -> None:
    global _work, _halt
    _work, _halt = work, halt


def _go_on() -> None:
    parent = multiprocessing.parent_process()
    if (_halt is not None and _halt.is_set()) or (parent is not None and not parent.is_alive()):
        raise Halted("stopped, because another part of the copy failed")


def _set_aside(journal: StateJournal, source: str = SPANS) -> list[tuple[str, dict[str, Any], str, str]]:
    return [(name, json.loads(row), reason, scope) for name, row, reason, scope in journal.read("SELECT identity, row, reason, scope FROM quarantine WHERE source = ?", (source,))]


def _in_a_process(task: Callable[[Work, Quarantine, Done], None], *, source: str = SPANS) -> Done:
    """Run one task with a journal in memory, and say what happened."""
    assert _work is not None
    journal, done = StateJournal(":memory:"), Done()
    try:
        _go_on()
        task(_work, Quarantine(journal, limit=_work.max_quarantine_rows), done)
        done.finished = True
    except Halted:
        pass
    except Exception as exc:  # noqa: BLE001 - every one goes to the process that asked
        done.error = str(exc) or type(exc).__name__
    finally:
        done.aside = _set_aside(journal, source)
        journal.close()
    return done


def copy_part(part: Part) -> Done:
    def run(work: Work, quarantine: Quarantine, done: Done) -> None:
        copier = Copier(
            work.source, work.target, quarantine.journal, batch_rows=work.batch_rows, occupied=work.occupied,
            quarantine=quarantine, has_search_index=work.has_search_index, go_on=_go_on,
        )
        done.rows, done.tombstones = copier.copy_part(work.table, part, work.superseded)

    return _in_a_process(run)


def copy_table_part(part: Any) -> Done:
    """Copy one disjoint key partition of a large non-span table."""
    def run(work: Work, quarantine: Quarantine, done: Done) -> None:
        from .tables import spec_for

        spec = spec_for(work.table_spec_source)
        if spec is None or work.table_target is None or work.target is None:
            raise MigrationError(f"cannot copy table partition for {work.table_spec_source!r}")
        copier = Copier(
            work.source, work.target, quarantine.journal, batch_rows=work.batch_rows, occupied=work.occupied,
            quarantine=quarantine, go_on=_go_on,
        )
        done.table_read, done.rows, done.table_same_key = copier.copy_table_part(
            spec, work.table, work.table_target, part, empty=work.table_empty, stamps=work.table_stamps, stamp=work.table_stamp,
        )

    return _in_a_process(run, source=part.source)


def _zstd_backend() -> tuple[str, Any]:
    try:
        from compression import zstd as stdlib_zstd

        return "stdlib", stdlib_zstd
    except ImportError:
        pass
    try:
        import zstandard

        return "zstandard", zstandard
    except ImportError:
        raise ValueError(
            "--bulk-compress=zstd requires Python 3.14+ (compression.zstd) or the `zstandard` package"
        ) from None


def require_zstd() -> None:
    """Validate that a zstd backend is available before starting a bulk export."""
    _zstd_backend()


def _open_stage_write(path: pathlib.Path, compress: str) -> Any:
    if compress == "none":
        return path.open("wb")
    if compress == "zstd":
        kind, mod = _zstd_backend()
        if kind == "stdlib":
            return mod.open(path, "wb", level=3)
        raw = path.open("wb")
        return mod.ZstdCompressor(level=3).stream_writer(raw, closefd=True)
    raise ValueError(f"unsupported bulk compression: {compress!r}")


def _open_stage_read(path: pathlib.Path) -> Any:
    if path.suffix != ".zst":
        return path.open("rb")
    kind, mod = _zstd_backend()
    if kind == "stdlib":
        return mod.open(path, "rb")
    raw = path.open("rb")
    return io.BufferedReader(mod.ZstdDecompressor().stream_reader(raw, closefd=True))


def stage_rows(work: Work, quarantine: Quarantine, done: Done, number: int, parts: Iterable[Unit], go_on: Callable[[], None] = lambda: None) -> None:
    """Write the rows of ``parts``, which say what ``backfill`` would insert, to
    atomic temp files and rename them to ``spans-<number>-<n>.jsonl[.zst]`` on
    completion, for ``bulk-convert``."""
    parts_list = list(parts)
    ext = ".jsonl.zst" if work.compress == "zstd" else ".jsonl"
    index_dir = pathlib.Path(work.stage) / "search_index"
    if work.has_search_index:
        index_dir.mkdir(parents=True, exist_ok=True)
    retries = max(int(getattr(work.source, "retries", 0) or 0), 0)
    sleep = getattr(work.source, "_sleep", time.sleep)
    for attempt in range(retries + 1):
        fetch, handle, index_handle = item_reader(work.source), None, None
        span_pairs: list[tuple[pathlib.Path, pathlib.Path]] = []
        index_pairs: list[tuple[pathlib.Path, pathlib.Path]] = []
        rows_count = index_count = 0
        cur_span_rows = cur_span_bytes = 0
        cur_index_rows = cur_index_bytes = 0
        task_aside: list[tuple[str, dict[str, Any], str, str]] = []
        committed = False
        try:
            for part in parts_list:
                def set_aside(raw: Mapping[str, Any], error: Exception, scope: str = part.name) -> None:
                    task_aside.append((span_identity(raw), span_ids(raw), reason_of(error, SPAN_COLUMNS), scope))

                dropped = work.superseded.reader()
                kept = (row for row in read_spans(work.source, work.table, part, ordered=False) if not dropped(row))
                for batch in batches(kept, 500):
                    go_on()
                    for raw, row, extra in converted_span_parts(batch, fetch, set_aside):
                        try:
                            # Build and encode the shard row (and optional index row) in a single pass
                            # before writing to either file, so a refused row never leaks an index entry.
                            shard_row = shard_span_row(row, extra=extra)
                            index_line: bytes | None = None
                            if work.has_search_index:
                                index_row, whole = search_index_row(row)
                                if whole:
                                    mark_indexed(shard_row)
                                index_line = encoded(index_row)
                            line = encoded(shard_row)
                        except ValueError as exc:
                            set_aside(raw, exc)
                            continue
                        if index_line is not None:
                            if (
                                index_handle is None
                                or cur_index_rows >= work.file_rows
                                or (work.file_bytes > 0 and cur_index_rows > 0 and cur_index_bytes + len(index_line) > work.file_bytes)
                            ):
                                if index_handle:
                                    index_handle.close()
                                final = index_dir / f"search-index-{number:05d}-{len(index_pairs):03d}{ext}"
                                tmp = final.with_name(final.name + ".tmp")
                                index_pairs.append((tmp, final))
                                index_handle = _open_stage_write(tmp, work.compress)
                                cur_index_rows = cur_index_bytes = 0
                            index_handle.write(index_line)
                            index_count += 1
                            cur_index_rows += 1
                            cur_index_bytes += len(index_line)
                        if (
                            handle is None
                            or cur_span_rows >= work.file_rows
                            or (work.file_bytes > 0 and cur_span_rows > 0 and cur_span_bytes + len(line) > work.file_bytes)
                        ):
                            if handle:
                                handle.close()
                            final = pathlib.Path(work.stage) / f"spans-{number:05d}-{len(span_pairs):03d}{ext}"
                            tmp = final.with_name(final.name + ".tmp")
                            span_pairs.append((tmp, final))
                            handle = _open_stage_write(tmp, work.compress)
                            cur_span_rows = cur_span_bytes = 0
                        handle.write(line)
                        rows_count += 1
                        cur_span_rows += 1
                        cur_span_bytes += len(line)
            if handle:
                handle.close()
                handle = None
            if index_handle:
                index_handle.close()
                index_handle = None
            for identity, ids, reason, scope in task_aside:
                quarantine.add(SPANS, identity, ids, reason, scope=scope)
            for tmp, final in (*span_pairs, *index_pairs):
                os.replace(tmp, final)
            committed = True
            done.rows += rows_count
            done.files.extend(str(final) for _, final in span_pairs)
            done.search_index_rows += index_count
            done.search_index_files.extend(str(final) for _, final in index_pairs)
            return
        except AdapterError as exc:
            if not exc.transient or attempt >= retries:
                raise
            sleep(min(0.25 * 2**attempt, 10.0))
        finally:
            if handle:
                handle.close()
            if index_handle:
                index_handle.close()
            if not committed:
                for tmp, _ in (*span_pairs, *index_pairs):
                    tmp.unlink(missing_ok=True)


def stage_part(task: tuple[int, list[Part]]) -> Done:
    return _in_a_process(lambda work, quarantine, done: stage_rows(work, quarantine, done, *task, go_on=_go_on))


def load_search_index_rows(
    work: Work, done: Done, path: str, offset: int, go_on: Callable[[], None] = lambda: None
) -> None:
    """Insert one staged search-index file in bounded batches, resuming after ``offset`` committed rows."""
    if work.target is None:
        raise MigrationError("the target is required to load a search index")
    loader = Loader(work.target, SEARCH_INDEX_TABLE, work.batch_rows)
    done.search_index_file = path
    seen = 0
    try:
        with _open_stage_read(pathlib.Path(path)) as handle:
            for raw in handle:
                if not raw.strip():
                    continue
                if seen < offset:
                    seen += 1
                    continue
                go_on()
                loader.add_encoded(raw if raw.endswith(b"\n") else raw + b"\n")
                seen += 1
        loader.flush()
    finally:
        done.search_index_offset = offset + loader.stored
        done.search_index_rows = loader.stored


def load_search_index_file(task: tuple[str, int]) -> Done:
    """Insert one staged search-index file, resuming after its watermark."""
    return _in_a_process(lambda work, quarantine, done: load_search_index_rows(work, done, *task, go_on=_go_on))


def verify_part(units: list[tuple[Unit, dict[str, int]]]) -> Done:
    """Verify a chunk of span units in a spawned process."""
    def run(work: Work, quarantine: Quarantine, done: Done) -> None:
        from .live_verify import Verifier

        class Known:
            def __init__(self, found: tuple[str, ...]):
                self.found = set(found)

            def known(self, source: str, scope: str | None = None) -> set[str]:
                return self.found if source == SPANS else set()

        verifier = Verifier(
            work.source, work.target, work.verify_plan, work.verify_sources or {}, work.verify_targets or {},
            sample=work.verify_sample, page=work.verify_page, workers=work.verify_workers,
            quarantine=Known(work.verify_known_spans),
        )
        verifier._spans(work.table, units=dict(units), superseded=work.superseded, include_total=False)
        done.verify_levels = verifier.levels
        done.verify_compared = verifier.compared
        done.verify_drifted = verifier.drifted
        done.verify_aside = verifier.aside

    return _in_a_process(run)


def verify_table_part(part: Any) -> Done:
    """Verify one disjoint key partition of a large non-span table."""
    def run(work: Work, quarantine: Quarantine, done: Done) -> None:
        from .live_verify import verify_table_slice
        from .tables import spec_for

        spec = spec_for(work.table_spec_source)
        if spec is None or work.table_target is None or work.target is None:
            raise MigrationError(f"cannot verify table partition for {work.table_spec_source!r}")
        read, wrong, aside, unreadable, same_key, v4, v7 = verify_table_slice(
            work.source, work.target, spec, work.table, work.table_target,
            set(work.verify_known_table), extra_where=part.where_sql, batch_workers=1, go_on=_go_on,
        )
        done.verify_table_read = read
        done.verify_table_wrong = wrong
        done.verify_table_aside = aside
        done.verify_table_unreadable = unreadable
        done.verify_table_same_key = same_key
        done.verify_levels = {"V4": v4, "V7": v7}

    return _in_a_process(run, source=part.source)


def in_processes(run: Callable[[Any], Done], tasks: list[Any], work: Work, processes: int) -> Iterator[tuple[int, Done]]:
    """``run`` of every task, each with its place in ``tasks``, as it ends. After
    an error no other task starts and those at work stop at their next batch.
    What they have set aside still comes, and then that first error is raised.

    ``spawn``: a process that is copied from one with threads and open
    connections, as ``fork`` does, can hang in any of them.
    """
    context = multiprocessing.get_context("spawn")
    halt, error, finished = context.Event(), "", 0
    with ProcessPoolExecutor(max_workers=min(processes, len(tasks)), mp_context=context, initializer=_start, initargs=(work, halt)) as pool:
        waiting = {pool.submit(run, task): at for at, task in enumerate(tasks)}
        try:
            for future in as_completed(waiting):
                if future.cancelled():
                    continue
                done = future.result()
                finished += done.finished
                if done.error and not error:
                    error = done.error
                    halt.set()
                    for other in waiting:
                        other.cancel()
                yield waiting[future], done
        except BaseException:
            halt.set()
            for other in waiting:
                other.cancel()
            raise
    if error or finished != len(tasks):
        raise MigrationError(error or f"{len(tasks) - finished} of {len(tasks)} parts did not come to their end")


__all__ = [
    "FILE_BYTES", "PART_BYTES", "PART_ROWS", "Done", "Part", "Work", "copy_part", "copy_table_part", "in_processes",
    "load_search_index_file", "load_search_index_rows", "parts_of", "parts_of_hours", "process_count", "require_zstd",
    "stage_part", "stage_rows", "verify_part", "verify_table_part",
]
