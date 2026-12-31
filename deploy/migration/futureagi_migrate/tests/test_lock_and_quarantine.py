"""The lock, the quarantine list and the plain rules, without a server."""

import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import sys

import pytest

from futureagi_migrate.adapters import AdapterError, Loader, Refusal, TrajectDBTarget
from futureagi_migrate.cli import main
from futureagi_migrate.engine import keys_listed
from futureagi_migrate.journal import LockHeld, MigrationLock, StateJournal
from futureagi_migrate.live_verify import Level, Verification
from futureagi_migrate.quarantine import Quarantine, TooManyQuarantined, reason_of
from futureagi_migrate.saved_metrics import SAVED_METRIC_COLUMNS, statements


def written(path, **owner):
    path.write_text(json.dumps({"host": socket.gethostname(), "pid": 1, "phase": "backfill", "started_at": "then", **owner}))
    return MigrationLock(path)


def dead_pid():
    done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True, check=True)
    return int(done.stdout)


def test_the_lock_of_a_dead_process_is_replaced(tmp_path):
    lock = written(tmp_path / "l", pid=dead_pid())
    assert lock.owner()["state"] == "dead"
    lock.acquire(phase="catchup")
    assert lock.replaced["phase"] == "backfill" and lock.owner()["phase"] == "catchup" and lock.owner()["state"] == "running"
    lock.release()
    assert lock.owner() is None


def test_a_running_process_keeps_its_lock_whatever_is_asked(tmp_path):
    lock = written(tmp_path / "l", pid=os.getppid())
    for break_lock in (False, True):
        with pytest.raises(LockHeld, match=f"pid {os.getppid()}"):
            lock.acquire(break_lock=break_lock)
    # One of another user cannot be asked, and that is no sign of death.
    with pytest.raises(LockHeld):
        written(tmp_path / "root", pid=1).acquire(break_lock=True)


@pytest.mark.parametrize("text", [json.dumps({"host": "another-host", "pid": 1, "phase": "x"}), "", "{", "[]", '{"pid": "x", "host": 1}'])
def test_a_lock_nobody_can_judge_needs_the_option(tmp_path, text):
    path = tmp_path / "l"
    path.write_text(text)
    with pytest.raises(LockHeld, match="--break-lock"):
        MigrationLock(path).acquire()
    assert path.read_text() == text
    lock = MigrationLock(path)
    lock.acquire(break_lock=True)
    lock.release()


def test_the_same_process_id_after_a_restart_is_not_the_owner(tmp_path):
    """The next container has the same host name and often the same process id."""
    lock = written(tmp_path / "l", pid=os.getpid())
    assert lock.owner()["state"] == "dead"
    lock.acquire()
    with pytest.raises(LockHeld):  # This time it is.
        MigrationLock(tmp_path / "l").acquire()
    lock.release()


def test_of_many_that_find_a_dead_lock_one_gets_it(tmp_path):
    written(tmp_path / "l", pid=dead_pid())
    code = (
        "import pathlib, sys, time; from futureagi_migrate.journal import MigrationLock, LockHeld\n"
        "try: MigrationLock(pathlib.Path(sys.argv[1])).acquire()\nexcept LockHeld: print('held')\nelse: print('got'); sys.stdout.flush(); time.sleep(3)"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    runs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "l")], stdout=subprocess.PIPE, text=True, env=env) for _ in range(8)]
    assert sorted(run.communicate()[0].strip() for run in runs) == ["got"] + ["held"] * 7


def test_release_leaves_the_lock_of_another(tmp_path):
    lock = MigrationLock(tmp_path / "l")
    lock.acquire()
    (tmp_path / "l").unlink()
    written(tmp_path / "l", pid=os.getppid())
    lock.release()
    assert (tmp_path / "l").exists()


def test_status_and_report_only_look(tmp_path, capsys):
    where = ["--state-dir", str(tmp_path / "state")]
    assert main([*where, "status"]) == 0 and not (tmp_path / "state").exists()
    assert main([*where, "plan"]) == 0
    written(tmp_path / "state" / "migration.lock", pid=os.getppid())
    capsys.readouterr()
    assert main([*where, "status"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["lock"]["state"] == "running" and shown["lock"]["pid"] == os.getppid() and "plan" in shown["receipts"]
    assert [event["event"] for event in shown["events"]] == ["finished", "started"]  # None of its own.
    assert main([*where, "report"]) == 0
    assert main([*where, "plan"]) == 4 and (tmp_path / "state" / "migration.lock").exists()


def test_a_journal_of_an_earlier_version_can_be_looked_at(tmp_path, capsys):
    journal = StateJournal(tmp_path / "migration_state.sqlite")
    journal.write("DROP TABLE quarantine")
    journal.close()
    assert main(["--state-dir", str(tmp_path), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["quarantined"] == {}


def test_the_quarantine_counts_each_row_once_and_has_an_end(tmp_path):
    aside = Quarantine(StateJournal(tmp_path / "j.sqlite"), limit=2)
    for _ in range(3):
        aside.add("spans", "a", {"id": "a"}, "why", scope="p/2026-12-01")
    aside.add("traces", "b", {"id": "b"}, "why")
    assert aside.by_table() == {"spans": 1, "traces": 1} and aside.known("spans", "p/2026-12-01") == {"a"} and not aside.known("spans", "p/2026-12-02")
    with pytest.raises(TooManyQuarantined, match="--max-quarantine-rows is 2"):
        aside.add("traces", "c", {"id": "c"}, "why")
    path = aside.write_receipt()
    assert path.stat().st_mode & 0o777 == 0o600 and [json.loads(line)["row"]["id"] for line in path.read_text().splitlines()] == ["a", "b", "c"]
    aside.clear("traces")
    aside.clear("spans", "p/2026-12-01")
    assert aside.count() == 0 and aside.write_receipt() is None and not path.exists()


def test_a_reason_never_quotes_the_customer():
    assert reason_of(ValueError("time data 'my secret' does not match format '%Y'")) == "time data '…' does not match format '…'"
    assert reason_of(Refusal("column 'vector' vector dimension mismatch: expected 384, got 768"), {"vector"}) == "column 'vector' vector dimension mismatch: expected 384, got 768"
    assert "secret" not in reason_of(KeyError("my secret"))


class Picky:
    """Takes a batch whole or not at all, as TrajectDB does."""

    def __init__(self, status=400, detail="Code: 62. DB::Exception: Invalid argument: no"):
        self.stored, self.calls, self.status, self.detail = [], 0, status, detail

    def insert(self, table, lines):
        self.calls += 1
        if any(b"bad" in line for line in lines):
            raise AdapterError("refused", status=self.status, detail=self.detail)
        self.stored += lines
        return len(lines)


def test_the_rows_of_a_refused_batch_are_told_apart():
    target, refused = Picky(), []
    loader = Loader(target, "t", 100, refused=lambda origin, error: refused.append((origin, str(error))))
    for n in range(64):
        loader.add({"n": n, "v": "bad" if n in (5, 40) else "ok"}, n)
    loader.add({"n": 64, "v": float("nan")}, 64)
    loader.flush()
    assert loader.stored == len(target.stored) == 62 and [json.loads(line)["n"] for line in target.stored] == [n for n in range(64) if n not in (5, 40)]
    assert [origin for origin, _ in refused] == [64, 5, 40] and refused[1][1] == "Invalid argument: no" and target.calls < 30


@pytest.mark.parametrize("status, detail", [(503, "busy"), (500, "Code: 241. DB::Exception: max_query_memory"), (0, ""), (401, "no key"), (400, "Code: 60. DB::Exception: no such table")])
def test_a_failure_of_the_server_blames_no_row(status, detail):
    loader = Loader(Picky(status, detail), "t", 100, refused=lambda origin, error: pytest.fail("a row was blamed"))
    loader.add({"v": "bad"})
    with pytest.raises(AdapterError):
        loader.flush()


def test_a_long_optimize_is_waited_for_and_asked_for_once(monkeypatch):
    asked = []

    def urlopen(request, timeout, context):
        asked.append((request.data, timeout))
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    target = TrajectDBTarget("http://127.0.0.1:1", sleep=lambda seconds: None)
    with pytest.raises(AdapterError):
        target.optimize("spans")
    assert asked == [(b"OPTIMIZE TABLE spans FINAL", 6 * 3600.0)]
    with pytest.raises(AdapterError):  # Anything else is tried again.
        target.execute("SELECT 1")
    assert len(asked) == 1 + 6


def test_the_parts_of_a_key_are_listed_apart():
    assert keys_listed(["a"], [["x"], ["x"], ["y'"]]) == "`a` IN ('x', 'y\\'')"
    assert keys_listed(["a", "b"], [["x", 1], ["y", 2]]) == "`a` IN ('x', 'y') AND `b` IN ('1', '2') AND concat(`a`, '|', `b`) IN ('x|1', 'y|2')"
    assert "concat" not in keys_listed(["a", "b"], [["x", 1]], joined=False)


@pytest.mark.parametrize("level, status, code", [
    ({"checked": 1}, "PASS", 0), ({"checked": 1, "error": "out of memory"}, "ERROR", 3), ({"error": "timeout"}, "ERROR", 3), ({"checked": 1, "error": "x", "mismatches": 1}, "DRIFT", 2),
])
def test_a_check_that_broke_off_is_no_drift_and_no_pass(level, status, code):
    found = Verification([Level("V1", "rows", checked=1), Level("V6", "mirror", **level)], 1, {}, [])
    assert (found.levels[1].status, found.exit_code, found.status) == (status, code, status)


def test_the_columns_of_saved_metrics_are_the_applications():
    path = pathlib.Path(__file__).parents[4] / "futureagi/tracer/services/derived_metrics/storage.py"
    spec = importlib.util.spec_from_file_location("metric_storage", path)
    sys.modules["metric_storage"] = storage = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(storage)
    assert {name: storage.ALL_TABLES[name].extensions for name in SAVED_METRIC_COLUMNS} == SAVED_METRIC_COLUMNS
    assert set(statements()) <= set(storage.extension_statements())
