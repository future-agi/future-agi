"""pytest plugin for Backend CI: records the id of every test this process collected.

Every shard collects the whole suite in its own process, and pytest-split
then keeps one group of it. That runs each test exactly once only when all
shards collect the same ids in the same order (pytest-split breaks ties
between equal times by position). An id that holds a per-process random value
(a uuid4() in a parametrize list) breaks it without any failure: one case runs
in two shards and another in none. Each shard records what it collected, in
collection order, and check_collected_ids.py fails the run when two records
differ.

    PYTHONPATH=.ci pytest -p collected_ids --ci-collected-ids=ids.txt ...
"""

import faulthandler
import fcntl
import hashlib
import inspect
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager

import pytest
from _pytest.faulthandler import fault_handler_stderr_fd_key
from _pytest.mark import MarkMatcher
from _pytest.mark.expression import Expression
from _pytest.mark.structures import normalize_mark_list
from _pytest.skipping import evaluate_skip_marks, evaluate_xfail_marks
from pytest import SubtestReport

# A few generated parameter ids are hundreds of kilobytes long. The digest
# covers the whole id; the text is for the person who reads a difference.
SHOWN_ID_LENGTH = 300


def receipt_nodeid(nodeid, full_nodeids):
    return nodeid if full_nodeids else nodeid[:SHOWN_ID_LENGTH]


# tfc/settings/xdist_isolation.py gives pytest-xdist worker gwN the ClickHouse
# database <base>_gwN and records <base> in this variable.
XDIST_BASE_CH_DATABASE = "FI_XDIST_BASE_CH_DATABASE"


def worker_neutral_reason(reason, environ=os.environ):
    """A skip reason as one process words it: <base>, not the worker's <base>_gwN.

    A runtime-skip rule (runtime-skips.json) then matches the same exact text in
    both modes. Outside xdist no base is recorded and the reason is unchanged.
    """
    base = environ.get(XDIST_BASE_CH_DATABASE)
    database = environ.get("CH25_DATABASE")
    if base and database and database != base:
        return reason.replace(database, base)
    return reason


def record(nodeids, path, *, full_nodeids=False):
    """One line per collected test, in collection order; no line for no test."""
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as out:
        for nodeid in nodeids:
            digest = node_key(nodeid)[:24]
            out.write(f"{digest} {receipt_nodeid(nodeid, full_nodeids)}\n")


def pytest_addoption(parser):
    # Receipt destinations belong to this invocation, not to child pytest
    # processes started by a test (including this plugin's own self-tests).
    parser.addoption("--ci-collected-ids", metavar="PATH")
    parser.addoption("--ci-eligible-ids", metavar="PATH")
    parser.addoption("--ci-terminal-ids", metavar="PATH")
    # Full ids of the tests that failed, for the shard's one retry.
    parser.addoption("--ci-failed-ids", metavar="PATH")
    # The overlay hashes complete IDs from private local receipts. The shared
    # shard receipts retain their bounded display text and existing format.
    parser.addoption("--ci-full-nodeids", action="store_true")
    # Per-test hang guard, off unless a timeout is given (see HangWatchdog).
    parser.addoption("--ci-test-timeout", type=float, default=None, metavar="SECONDS")
    # JSON object of test id -> seconds for the few tests known to run longer.
    parser.addoption("--ci-test-timeout-overrides", metavar="PATH")
    parser.addoption("--ci-hang-dump", metavar="PATH")
    # Dev pushes only: per test file, the repository files its tests ran, read
    # or listed (ImpactRecorder). Backend CI merges the shards' files into the
    # test-impact-map artifact (merge_impact_map.py).
    parser.addoption("--ci-impact-map", metavar="PATH")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config, parser, args):
    # Before the root conftest and Django start: what runs then runs outside
    # every test, and the map lists it as a session input.
    path = getattr(early_config.known_args_namespace, "ci_impact_map", None)
    if path:
        recorder = ImpactRecorder(path, early_config.rootpath.parent)
        if recorder.start():
            early_config.pluginmanager.register(recorder, "ci-impact-recorder")
    return (yield)


def pytest_configure(config):
    # workerinput, not PYTEST_XDIST_WORKER: a pytest a test starts inherits the
    # variable, and must not wait for the lock its parent holds.
    if workerinput := getattr(config, "workerinput", None):
        config.pluginmanager.register(
            ExclusiveTests(xdist_lock_path(workerinput["testrunuid"])),
            "ci-exclusive-tests",
        )
    if (timeout := config.getoption("--ci-test-timeout")) is not None:
        config.pluginmanager.register(
            HangWatchdog(
                config,
                timeout,
                config.getoption("--ci-hang-dump"),
                overrides=load_timeout_overrides(
                    config.getoption("--ci-test-timeout-overrides")
                ),
            ),
            "ci-hang-watchdog",
        )
    if path := config.getoption("--ci-eligible-ids"):
        config.pluginmanager.register(EligibleInventory(path, config.option.markexpr))
    if path := config.getoption("--ci-terminal-ids"):
        config.pluginmanager.register(
            TerminalRecorder(path, full_nodeids=config.getoption("--ci-full-nodeids"))
        )
    if path := config.getoption("--ci-failed-ids"):
        config.pluginmanager.register(FailedIds(path))


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # tryfirst: before -m and pytest-split deselect anything.
    path = config.getoption("--ci-collected-ids")
    # Under pytest-xdist every worker collects the same ids (xdist checks);
    # worker gw0 alone writes them.
    worker = getattr(config, "workerinput", {}).get("workerid", "gw0")
    if path and worker == "gw0":
        record(
            (item.nodeid for item in items),
            path,
            full_nodeids=config.getoption("--ci-full-nodeids"),
        )


# An unsharded, marker-filtered collection supplies the expected inventory.
# A second process records terminal outcomes; a collected ID is not a result.
def node_key(nodeid):
    return hashlib.sha256(nodeid.encode("utf-8", "surrogateescape")).hexdigest()


def unittest_skip(item):
    return any(
        getattr(obj, "__unittest_skip__", False)
        for obj in (getattr(item, "obj", None), getattr(item, "cls", None))
    )


def expected_outcome(item):
    # Use the locked pytest's own condition evaluator (including inherited
    # module/class marks); a skip mark with a false condition is not a waiver.
    if unittest_skip(item) or evaluate_skip_marks(item) is not None:
        return "skip"
    xfail = evaluate_xfail_marks(item)
    if xfail is not None:
        return "xfail" if xfail.strict else "xfail-or-xpass"
    return "pass"


LIVE_EXAMPLES = {
    "ee/experiments/src/agent/test_flow.py",
    "ee/experiments/src/agent/test_flow_halueval.py",
    "ee/experiments/src/playground/test_conversation.py",
    "ee/experiments/src/playground/test_rag.py",
}


class EligibleInventory:
    def __init__(self, path, markexpr):
        self.path = path
        self.expression = Expression.compile(markexpr) if markexpr else None

    @pytest.hookimpl(wrapper=True)
    def pytest_make_collect_report(self, collector):
        report = yield
        if report.skipped and report.nodeid in LIVE_EXAMPLES and self.expression:
            # A module-level skip aborts the import before pytest can attach
            # module marks to items. Read the declarations that actually ran,
            # without importing the live example a second time. pytest drops
            # report.call immediately after this hook (collect_one_node).
            for entry in report.call.excinfo.traceback:
                if entry.path == collector.path and entry.name == "<module>":
                    marks = entry.frame.f_globals.get("pytestmark", [])
                    if not isinstance(marks, list):
                        marks = [marks]
                    matcher = MarkMatcher.from_markers(normalize_mark_list(marks))
                    report.ci_example_excluded = not self.expression.evaluate(matcher)
                    break
        return report

    def pytest_collectreport(self, report):
        if not report.skipped:
            return
        reason = (
            str(report.longrepr[-1])
            if isinstance(report.longrepr, tuple)
            else str(report.longrepr)
        )
        # OSS cannot import the private EE package. Collection-time skips for
        # other reasons hide whole modules from both discovery and execution.
        if os.environ.get("IS_INTERNAL_RUN") == "false" and (
            "requires ee/" in reason
            or "could not import 'ee." in reason
            or "Enterprise Edition required" in reason
        ):
            return
        # These four modules opt out before importing network-backed examples.
        # Accept that exact opt-out only when their declared marks exclude them.
        if (
            report.nodeid in LIVE_EXAMPLES
            and reason
            == "Skipped: Experimental live LLM example; set RUN_EXPERIMENT_EXAMPLES=1 to run."
            and os.environ.get("RUN_EXPERIMENT_EXAMPLES") != "1"
            and getattr(report, "ci_example_excluded", False)
        ):
            return
        pytest.exit(
            f"unexpected collection skip: {report.nodeid}: {reason}", returncode=1
        )

    def pytest_sessionfinish(self, session, exitstatus):
        # collection_finish also runs after an interrupted partial collection.
        if exitstatus != pytest.ExitCode.OK:
            return
        eligible = [
            [
                node_key(item.nodeid),
                item.nodeid[:SHOWN_ID_LENGTH],
                expected_outcome(item),
            ]
            for item in session.items
        ]
        with open(self.path, "w", encoding="utf-8") as out:
            json.dump(eligible, out)


def load_timeout_overrides(path):
    """Read {test id: seconds} for tests allowed longer than the default.

    The file is reviewed CI configuration, so anything other than an object of
    non-empty test ids to positive numbers stops the run instead of being
    ignored.
    """
    if not path:
        return {}
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise pytest.UsageError(f"{path}: expected an object of test id -> seconds")
    for nodeid, seconds in data.items():
        if (
            not nodeid
            or isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or seconds <= 0
        ):
            raise pytest.UsageError(
                f"{path}: {nodeid!r} needs a positive number of seconds"
            )
    return {nodeid: float(seconds) for nodeid, seconds in data.items()}


def xdist_lock_path(testrunuid):
    """The lock file the workers of one pytest-xdist run share."""
    return os.path.join(tempfile.gettempdir(), f"ci-xdist-{testrunuid}.lock")


@contextmanager
def hold_test_lock(path, *, exclusive):
    """Hold the run's test lock while one test runs on this xdist worker.

    Every test holds it shared; an exclusive test holds it alone, so it runs
    while no other worker runs a test. flock gives a waiting exclusive lock no
    priority over new shared ones, so each test first passes a gate: an
    exclusive test keeps the gate while it waits and runs, and the other
    workers finish their current test, then wait at the gate. Closing the files
    releases both locks, also when the process dies.
    """
    with open(f"{path}.gate", "a") as gate, open(path, "a") as tests:
        fcntl.flock(gate, fcntl.LOCK_EX)
        fcntl.flock(tests, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        if not exclusive:
            fcntl.flock(gate, fcntl.LOCK_UN)
        yield


class ExclusiveTests:
    """Under pytest-xdist, runs each `exclusive` test while no other worker runs one.

    For tests whose deadlines or page budgets do not hold under the CPU and
    ClickHouse load of the other workers. The `serial` xdist group only keeps
    tests on one worker, and needs --dist loadgroup. Registered on xdist
    workers only, so one process and the shard's -n 0 retry never wait.
    """

    def __init__(self, path):
        self.path = path

    # Outermost: the wait is outside the HangWatchdog's limit and outside the
    # setup, call and teardown durations.
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item, nextitem):
        exclusive = item.get_closest_marker("exclusive") is not None
        with hold_test_lock(self.path, exclusive=exclusive):
            return (yield)


class HangWatchdog:
    """Ends the process, with every thread's stack, when one test runs too long.

    A test that blocks in native code (chdb, a database driver) never returns
    to the interpreter, so a Python timer or signal.alarm handler cannot run
    until the job's own cancel, which leaves no stack and skips the receipt
    uploads. faulthandler.dump_traceback_later arms a watchdog thread written
    in C that does not need the interpreter or the GIL: on expiry it writes all
    thread stacks to the file and exits the process with status 1. It reads
    the other threads' frames while they keep running, so the dump of a busy
    thread can end early or the process can die on a signal instead (a CI run
    saw exit 139 with the main thread's stack cut short). Either way the
    shard fails, and the file names the test, the timeout and most stacks.

    A test listed in --ci-test-timeout-overrides gets its own limit instead of
    the default, and its armed line names that limit.

    pytest's built-in faulthandler plugin cancels the same timer whenever a
    setup or call raises (and on each failing subtest), so the watchdog
    re-arms it for the test's remaining time after that hook: the limit
    covers the whole protocol, including the teardown of a failed test.

    There is one timer per process, so this must not be combined with the
    pytest.ini option faulthandler_timeout (pytest's own plugin arms the same
    timer for each test and would cancel or replace this one). Under
    pytest-xdist every worker process registers its own watchdog.

    The dump file is opened once and kept open: faulthandler writes to the raw
    file descriptor from C, and keeps no reference of its own to a file object
    that is closed. Without --ci-hang-dump the dump goes to the stderr the
    process started with, not to the descriptor pytest's capture replaced.
    That descriptor is recorded by pytest's own faulthandler plugin in its
    pytest_configure, which may run after this plugin's, so the default file is
    opened lazily at the first test, after every configure has run.
    """

    def __init__(self, config, timeout, path=None, overrides=None):
        self.config = config
        self.timeout = timeout
        self.overrides = overrides or {}
        # Monotonic deadline of the test being run, None between tests.
        self.deadline = None
        self.file = None
        if path:
            self.file = open(path, "a", encoding="utf-8", buffering=1)

    def _open_default(self):
        fd = self.config.stash.get(fault_handler_stderr_fd_key, None)
        if fd is None:
            fd = sys.__stderr__.fileno()
        self.file = os.fdopen(os.dup(fd), "w", encoding="utf-8", buffering=1)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        if self.file is None:
            self._open_default()
        limit = self.overrides.get(item.nodeid)
        if limit is None:
            limit = self.timeout
            self.file.write(f"armed {item.nodeid}\n")
        else:
            self.file.write(f"armed {item.nodeid} limit={limit:g}s\n")
        self.file.flush()
        self.deadline = time.monotonic() + limit
        faulthandler.dump_traceback_later(limit, exit=True, file=self.file)
        try:
            return (yield)
        finally:
            self.deadline = None
            faulthandler.cancel_dump_traceback_later()

    @pytest.hookimpl(trylast=True)
    def pytest_exception_interact(self, node, call, report):
        # pytest's own faulthandler plugin cancels the process-wide timer here
        # (tryfirst) on every setup or call error and every failing subtest.
        # Re-arm it for the time this test has left, so a teardown that blocks
        # after a failure still ends with a dump. Collection errors also reach
        # this hook; outside a test there is nothing to re-arm.
        if self.deadline is None:
            return
        remaining = max(self.deadline - time.monotonic(), 0.001)
        faulthandler.dump_traceback_later(remaining, exit=True, file=self.file)

    def pytest_unconfigure(self, config):
        faulthandler.cancel_dump_traceback_later()
        if self.file is not None:
            self.file.close()


class TerminalRecorder:
    def __init__(self, path, *, full_nodeids=False):
        self.path = path
        self.full_nodeids = full_nodeids
        self.phases = {}
        self.worker = False

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        status = report.outcome
        if hasattr(report, "wasxfail"):
            status = "xfail" if report.skipped else "xpass"
        elif report.skipped:
            # A declared skip is exactly what the inventory's evaluator expects:
            # a unittest skip or a skip/skipif mark that holds at setup. Pytest
            # also reports fixture-raised skips (importorskip, skip()) at the
            # item's location, so the exception's location flag cannot tell
            # them apart; those are runtime skips.
            status = (
                "declared-skip"
                if unittest_skip(item)
                or (call.when == "setup" and evaluate_skip_marks(item) is not None)
                else "runtime-skip"
            )
        report.ci_terminal_status = status
        if status == "runtime-skip":
            # Worded here, in the process that ran the test: under xdist the
            # controller does not know the worker's database.
            reason = report.longrepr
            report.ci_skip_reason = worker_neutral_reason(
                str(reason[-1] if isinstance(reason, tuple) else reason)
            )

    def pytest_sessionstart(self, session):
        # Under pytest-xdist the controller receives every worker's reports,
        # with ci_terminal_status set by the worker; only the controller writes.
        self.worker = hasattr(session.config, "workerinput")

    def pytest_runtest_logreport(self, report):
        if self.worker:
            return
        # Pytest 9 emits a call report for each unittest.subTest as well as
        # the item's own call. Only the latter completes the item's protocol.
        phases = self.phases.setdefault(report.nodeid, [])
        phase = [report.when, report.ci_terminal_status]
        if report.ci_terminal_status == "runtime-skip":
            phase.append(report.ci_skip_reason)
        if isinstance(report, SubtestReport):
            if report.ci_terminal_status != "passed":
                phase[0] = "subtest"
                phases.append(phase)
            return
        phases.append(phase)
        if report.when == "teardown":
            with open(self.path, "a", encoding="utf-8") as out:
                out.write(
                    json.dumps(
                        [
                            node_key(report.nodeid),
                            receipt_nodeid(report.nodeid, self.full_nodeids),
                            phases,
                        ]
                    )
                    + "\n"
                )
            del self.phases[report.nodeid]


class FailedIds:
    """Writes the full id of every test with a failed phase, once the session ends.

    Backend CI re-runs these tests once in a new process (backend-ci.yml, Run
    shard). The receipts cut long ids short, so they cannot name the tests to
    re-run. A process the HangWatchdog ended never reaches the session's end and
    writes no file, so a shard with tests that never ran is not retried.
    """

    def __init__(self, path):
        self.path = path
        self.failed = {}

    def pytest_runtest_logreport(self, report):
        if report.failed:
            self.failed[report.nodeid] = None

    def pytest_sessionfinish(self, session, exitstatus):
        # Under pytest-xdist only the controller holds every worker's reports.
        if hasattr(session.config, "workerinput"):
            return
        with open(self.path, "w", encoding="utf-8", errors="surrogateescape") as out:
            out.writelines(f"{nodeid}\n" for nodeid in self.failed)


class ImpactRecorder:
    """Records, per test file, the repository files its tests ran, read or listed.

    ran: every repository .py file in which a function started (sys.monitoring
    PY_START). Module and class bodies are left out (no CO_NEWLOCALS), so
    imports do not add every module they load. read: every repository file
    that is not Python, from the "open" audit event. listed: every repository
    directory that repository code listed (os.listdir, os.scandir, glob.glob,
    pathlib); a listing by the import system, pytest's collection or another
    installed package is left out. opaque: the tests started a Python
    process or forked; code in a child is not seen.

    The key is the test file of the item being run, and stays so until the
    next item starts: module fixtures finalize in the last item of their
    file. Before the first test (collection, the root conftest, Django
    setup) and inside session-scoped fixtures, the key is the session ("").
    Every test may depend on what runs there.

    Cost: the callback returns DISABLE, so each function reports once per
    key, and restart_events() re-arms them when the key changes. That is one
    callback per function per test file, not one per call.

    A callback or audit hook that raised would raise inside the test's own
    code, so neither ever raises. Paths are relative to the repository root
    (the parent of pytest's rootdir), with "/" separators.
    """

    TOOL_IDS = (3, 4)
    IGNORED_PARTS = {
        ".venv",
        "site-packages",
        "__pycache__",
        ".git",
        ".pytest_cache",
        "node_modules",
    }
    AUDITED = frozenset(
        {
            "open",
            "os.listdir",
            "os.scandir",
            "glob.glob",
            "subprocess.Popen",
            "os.fork",
            "os.posix_spawn",
            "os.exec",
            "os.system",
        }
    )

    def __init__(self, path, root):
        self.path = path
        self.root = os.path.abspath(root) + os.sep
        self.stdlib = os.path.dirname(os.__file__) + os.sep
        self.names = {}
        self.records = {}
        self.key = ""
        self.tool = None
        self.active = False
        self.faults = 0
        self.first_fault = None
        self._use(self.key)

    def _failed(self, exc):
        """Counts a swallowed error; sessionfinish reports it once.

        Writing from a callback or audit hook could itself raise, or
        recurse through the audit hook, so this only keeps two values.
        """
        self.faults += 1
        if self.first_fault is None:
            self.first_fault = repr(exc)

    def _use(self, key):
        record = self.records.get(key)
        if record is None:
            record = self.records[key] = {
                "ran": set(),
                "read": set(),
                "listed": set(),
                "opaque": False,
            }
        self.current = record
        self.ran = record["ran"]

    def start(self):
        monitoring = getattr(sys, "monitoring", None)
        if monitoring is None:
            sys.stderr.write("ci-impact: no sys.monitoring; no impact data\n")
            return False
        for tool in self.TOOL_IDS:
            if monitoring.get_tool(tool) is None:
                break
        else:
            sys.stderr.write("ci-impact: no free monitoring tool id; no impact data\n")
            return False
        self.disable = monitoring.DISABLE
        self.tool = tool
        monitoring.use_tool_id(tool, "ci-impact")
        monitoring.register_callback(tool, monitoring.events.PY_START, self._started)
        monitoring.set_events(tool, monitoring.events.PY_START)
        self.active = True
        sys.addaudithook(self._audit)
        return True

    def switch(self, key):
        if key == self.key or not self.active:
            return
        try:
            self.key = key
            self._use(key)
            # Re-arms the events every tool disabled, not only this one's.
            sys.monitoring.restart_events()
        except Exception as exc:  # noqa: BLE001 - never raise into the test
            self._failed(exc)

    def relative(self, name):
        try:
            found = self.names.get(name)
            if found is None:
                text = os.fsdecode(name)
                full = os.path.abspath(text)
                found = ""
                # "<frozen os>", "<string>": code with no file of its own.
                if not text.startswith("<") and full.startswith(self.root):
                    parts = full[len(self.root) :].split(os.sep)
                    if not self.IGNORED_PARTS.intersection(parts):
                        found = "/".join(parts)
                # A relative name resolves against the current directory,
                # which a test can change: remember absolute names only.
                if os.path.isabs(text):
                    self.names[name] = found
            return found
        except Exception as exc:  # noqa: BLE001 - never raise into the test
            self._failed(exc)
            return ""

    def _started(self, code, offset):
        try:
            if code.co_flags & inspect.CO_NEWLOCALS:
                if path := self.relative(code.co_filename):
                    self.ran.add(path)
        except Exception as exc:  # noqa: BLE001 - never raise into the test
            self._failed(exc)
        return self.disable

    def _audit(self, event, args):
        if event not in self.AUDITED or not self.active:
            return
        try:
            record = self.current
            if event == "open":
                if isinstance(args[0], (str, bytes, os.PathLike)):
                    path = self.relative(args[0])
                    if path and not path.endswith((".py", ".pyc")):
                        record["read"].add(path)
            elif event in ("os.listdir", "os.scandir"):
                target = "." if args[0] is None else args[0]
                if isinstance(target, (str, bytes, os.PathLike)):
                    if (path := self.relative(target)) and self._listed_by_repo():
                        record["listed"].add(path)
            elif event == "glob.glob":
                if not self._listed_by_repo():
                    return
                pattern = os.fsdecode(args[0])
                magic = [at for at in map(pattern.find, "*?[") if at >= 0]
                static = os.path.dirname(pattern[: min(magic, default=len(pattern))])
                if path := self.relative(static or "."):
                    record["listed"].add(path)
            elif event == "subprocess.Popen":
                executable, command = args[0], args[1]
                words = [command] if isinstance(command, (str, bytes)) else command
                text = " ".join(
                    os.fsdecode(word) for word in [executable or "", *words]
                )
                first = os.path.basename(os.fsdecode(executable or words[0]))
                if "python" in text or "pytest" in text or first == "uv":
                    record["opaque"] = True
            else:
                record["opaque"] = True
        except Exception as exc:  # noqa: BLE001 - never raise into the test
            self._failed(exc)

    def _listed_by_repo(self):
        """Whether the nearest caller outside the standard library is repository code.

        Frame 0 is this method and 1 is _audit; the listing call is above.
        The import system's own listings (FileFinder) never count.
        """
        frame = sys._getframe(2)
        while frame is not None:
            name = frame.f_code.co_filename
            if name.startswith("<frozen importlib"):
                return False
            if not (name.startswith("<") or name.startswith(self.stdlib)):
                return bool(self.relative(name))
            frame = frame.f_back
        return False

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item, nextitem):
        self.switch(self.relative(str(item.path)))
        return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if fixturedef.scope != "session":
            return (yield)
        key = self.key
        self.switch("")
        try:
            return (yield)
        finally:
            self.switch(key)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if not self.active:
            return
        self.active = False
        try:
            monitoring = sys.monitoring
            monitoring.set_events(self.tool, 0)
            monitoring.register_callback(self.tool, monitoring.events.PY_START, None)
            monitoring.free_tool_id(self.tool)
            if self.faults:
                sys.stderr.write(
                    f"ci-impact: {self.faults} recorder errors, first: {self.first_fault}\n"
                )
            self.write()
        except Exception as exc:  # noqa: BLE001 - impact data never fails a shard
            sys.stderr.write(f"ci-impact: no impact data: {exc!r}\n")

    def write(self):
        """One JSON file: every path once in "paths", records by index."""
        index = {}

        def numbers(paths):
            return sorted(index.setdefault(path, len(index)) for path in paths)

        def entry(record):
            return {
                "ran": numbers(record["ran"]),
                "read": numbers(record["read"]),
                "listed": numbers(record["listed"]),
                "opaque": record["opaque"],
            }

        document = {
            "version": 1,
            "tests": {
                key: entry(record)
                for key, record in sorted(self.records.items())
                if key
            },
            "session": entry(self.records[""]),
        }
        document["paths"] = list(index)
        staged = f"{self.path}.tmp"
        with open(staged, "w", encoding="utf-8", errors="surrogateescape") as out:
            json.dump(document, out, separators=(",", ":"))
        os.replace(staged, self.path)
