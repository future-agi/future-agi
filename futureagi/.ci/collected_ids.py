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

With --ci-shard-plan (shard_plan.py), a leg collects only the test files the
run's plan gives it, keeps only its own tests of a file the plan splits by
test, and records that share instead; check_collected_ids.py --legs then
proves that the shares partition the unsharded collection.
"""

import faulthandler
import fnmatch
import hashlib
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest
from _pytest.faulthandler import fault_handler_stderr_fd_key
from _pytest.mark import MarkMatcher
from _pytest.mark.expression import Expression
from _pytest.mark.structures import normalize_mark_list
from _pytest.skipping import evaluate_skip_marks, evaluate_xfail_marks
from pytest import SubtestReport


def _sibling(name):
    # Loaded by path: this plugin is imported by name under PYTHONPATH=.ci and
    # by path in its self-tests, and neither puts .ci on sys.path for certain.
    spec = importlib.util.spec_from_file_location(
        f"_ci_{name}", Path(__file__).with_name(f"{name}.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


shard_plan = _sibling("shard_plan")

# A few generated parameter ids are hundreds of kilobytes long. The digest
# covers the whole id; the text is for the person who reads a difference.
SHOWN_ID_LENGTH = 300


def receipt_nodeid(nodeid, full_nodeids):
    return nodeid if full_nodeids else nodeid[:SHOWN_ID_LENGTH]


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
    # The overlay hashes complete IDs from private local receipts. The shared
    # shard receipts retain their bounded display text and existing format.
    parser.addoption("--ci-full-nodeids", action="store_true")
    # Per-test hang guard, off unless a timeout is given (see HangWatchdog).
    parser.addoption("--ci-test-timeout", type=float, default=None, metavar="SECONDS")
    # JSON object of test id -> seconds for the few tests known to run longer.
    parser.addoption("--ci-test-timeout-overrides", metavar="PATH")
    parser.addoption("--ci-hang-dump", metavar="PATH")
    # This leg's share of the run's shard plan (ShardSelection). All four or none.
    parser.addoption("--ci-shard-plan", metavar="PATH")
    parser.addoption("--ci-shard-suite", metavar="SUITE")
    parser.addoption("--ci-shard-group", type=int, metavar="N")
    parser.addoption("--ci-shard-splits", type=int, metavar="N")


def pytest_configure(config):
    shard = [
        config.getoption(name)
        for name in (
            "--ci-shard-plan",
            "--ci-shard-suite",
            "--ci-shard-group",
            "--ci-shard-splits",
        )
    ]
    if any(value is not None for value in shard):
        if any(value is None for value in shard):
            raise pytest.UsageError(
                "--ci-shard-plan, --ci-shard-suite, --ci-shard-group and"
                " --ci-shard-splits go together"
            )
        path, suite, group, splits = shard
        try:
            entry = shard_plan.suite_plan(shard_plan.load(path), suite, splits)
        except (OSError, ValueError) as exc:
            raise pytest.UsageError(f"{path}: {exc}") from None
        if not 1 <= group <= splits:
            raise pytest.UsageError(f"--ci-shard-group {group} is not 1..{splits}")
        config.pluginmanager.register(
            ShardSelection(config, entry, group), "ci-shard-selection"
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


class ShardSelection:
    """Collects only the test files the run's shard plan gives this leg.

    pytest asks pytest_ignore_collect about every directory and file it walks.
    This answers only for test files (python_files) and only "ignore" or "no
    opinion", so pytest's own rules (norecursedirs, --ignore, collect_ignore,
    the conftest hooks) still apply to every file this leg keeps: it collects
    exactly the files a full collection would, minus the other legs' files.
    Directories are walked as before, so the same conftest files load.
    """

    def __init__(self, config, entry, group):
        self.root = Path(config.rootpath)
        self.patterns = config.getini("python_files")
        self.entry = entry
        self.group = group

    @pytest.hookimpl(tryfirst=True)
    def pytest_ignore_collect(self, collection_path):
        if not any(fnmatch.fnmatch(collection_path.name, p) for p in self.patterns):
            return None
        try:
            path = Path(collection_path).relative_to(self.root).as_posix()
        except ValueError:
            return None
        if collection_path.is_dir():
            return None
        return None if shard_plan.collects(self.entry, path, self.group) else True

    def split(self, items):
        """(this leg's items, the others): a file split by test keeps only the
        tests the plan gives this leg."""
        kept, dropped = [], []
        for item in items:
            path = shard_plan.file_of(item.nodeid)
            owner = shard_plan.leg_of(self.entry, path, node_key(item.nodeid)[:24])
            (kept if owner == self.group else dropped).append(item)
        return kept, dropped


def pytest_collection_finish(session):
    """Import the URLconf once, with no workspace bound, before any test runs.

    A leg that collects only its own files may import the view modules on its
    first request, while a test has a workspace bound (test settings leave out
    the middleware that clears it). Class-level querysets built then stay
    filtered to that workspace for the whole process. Collecting the whole
    suite used to import them early by accident; this does it on purpose.
    """
    if session.config.option.collectonly:
        return
    try:
        from django.conf import settings
        from django.urls import get_resolver

        from tfc.middleware.workspace_context import clear_workspace_context
    except ImportError:
        return
    if not settings.configured:
        return
    clear_workspace_context()
    _ = get_resolver().url_patterns


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # tryfirst: before -m and pytest-split deselect anything.
    selection = config.pluginmanager.get_plugin("ci-shard-selection")
    if selection is not None:
        kept, dropped = selection.split(items)
        if dropped:
            items[:] = kept
            config.hook.pytest_deselected(items=dropped)
    path = config.getoption("--ci-collected-ids")
    if path:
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

    def pytest_runtest_logreport(self, report):
        # Pytest 9 emits a call report for each unittest.subTest as well as
        # the item's own call. Only the latter completes the item's protocol.
        phases = self.phases.setdefault(report.nodeid, [])
        phase = [report.when, report.ci_terminal_status]
        if report.ci_terminal_status == "runtime-skip":
            reason = report.longrepr
            phase.append(str(reason[-1] if isinstance(reason, tuple) else reason))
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
