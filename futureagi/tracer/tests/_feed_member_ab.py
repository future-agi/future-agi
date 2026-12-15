"""Pinned source loader and common apparatus for the feed projection experiment."""

import ast
import builtins
import hashlib
import uuid
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from time import perf_counter_ns
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from django.db import connection
from django.db.models import F, Q, QuerySet

from tracer.models.trace_error_analysis import ErrorClusterTraces

FIXTURES = Path(__file__).parent / "fixtures" / "feed_member_ab"
PINS = {
    "A": "6783469a618ab2ac57364a10d5c92d5e9c444ac7",
    "B": "a3a04ddfa82590e3b7638c39c3f9560a1399e178",
}
HASHES = {
    "before.py.txt": "cbda818c00302481fa4022d777526d214af75b9d75d7e513c9a7c7fc61f3bfbd",
    "after.py.txt": "1c9d037d5ab45ddfe03db6ab4f95908f12f017d3927f03f212306aba2d912c84",
    "membership.py.txt": "153de3792477096b488b92c4fbff46e7304fabe827c03daf8d30b01f347ea1e4",
}
KEY = ("trace_id", "trace_session_id", "cluster_id", "cluster__project_id")
SESSION_KEY = (KEY[2], KEY[0], KEY[1], KEY[3])


def _tree(name):
    data = (FIXTURES / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != HASHES[name]:
        raise ValueError(f"snapshot mismatch: {name}")
    return ast.parse(data, filename=str(FIXTURES / name))


def _one(matches, label):
    if len(matches) != 1:
        raise ValueError(f"expected one {label}, found {len(matches)}")
    return matches[0]


def _function(tree, name):
    return _one(
        [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name],
        name,
    )


def _assignment(tree, *names):
    matches = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            items = target.elts if isinstance(target, ast.Tuple) else [target]
            if tuple(getattr(item, "id", None) for item in items) == names:
                matches.append(node)
    return _one(matches, names)


def _compile(nodes, name):
    return compile(
        ast.Module(body=nodes, type_ignores=[]), str(FIXTURES / name), "exec"
    )


def load_arms():
    if not __debug__:
        raise RuntimeError("projection experiment requires active oracle assertions")
    name = "membership.py.txt"
    selector = {
        "ErrorClusterTraces": ErrorClusterTraces,
        "F": F,
        "Q": Q,
        "QuerySet": QuerySet,
        "Any": Any,
    }
    exec(_compile([_function(_tree(name), "current_memberships")], name), selector)
    module = SimpleNamespace(current_memberships=selector["current_memberships"])

    # The unchanged _current_memberships has a function-local import. Resolve
    # it only in the snapshots' namespaces; never patch the installed module.
    def pinned_import(name, globals_, locals_, fromlist, level):
        if (name, fromlist, level) != (
            "tracer.services.feed_escalation_inputs",
            ("current_memberships",),
            0,
        ):
            raise ImportError(f"unexpected snapshot import: {name}")
        return module

    bindings = {
        "__builtins__": {**vars(builtins), "__import__": pinned_import},
        "datetime": datetime,
        "UTC": UTC,
        "uuid": uuid,
        "QuerySet": QuerySet,
    }
    programs = {}
    for arm, name in (("A", "before.py.txt"), ("B", "after.py.txt")):
        tree = _tree(name)
        functions = [
            "_current_memberships",
            "_session_traces_map",
            "_fetch_users_affected_batch",
            "_fetch_sessions_batch",
        ]
        caller = _function(tree, "list_clusters")
        nodes = []
        calls = [_assignment(caller, "cluster_pks")]
        if arm == "A":
            calls.append(_assignment(caller, "users_map"))
            calls.append(_assignment(caller, "sessions_map"))
        else:
            nodes.append(_assignment(tree, "_MemberKey"))
            functions.extend(["_cluster_member_keys", "_user_and_session_counts"])
            calls.append(_assignment(caller, "users_map", "sessions_map"))
        nodes.extend(_function(tree, fn) for fn in functions)
        assert calls == sorted(calls, key=lambda n: n.lineno)
        programs[arm] = _compile(sorted(nodes, key=lambda n: n.lineno) + calls, name)

    def run(arm, clusters, reader):
        ns = dict(bindings, clusters=clusters, get_reader=lambda: nullcontext(reader))
        exec(programs[arm], ns)
        return ns["users_map"], ns["sessions_map"]

    return run


class PairMismatch(AssertionError):
    def __init__(self, method, expected, actual):
        super().__init__(
            f"{method}: {len(actual - expected)} extra, {len(expected - actual)} missing pairs"
        )
        self.method, self.expected, self.actual = method, expected, actual


class RecordingReader:
    """Keys come from the seed, never the queryset. Reject before answering."""

    def __init__(self, users, sessions, turns=None):
        self.users = users
        self.sessions = sessions
        self.turns = turns or {}
        self.calls = Counter()
        self.pair_counts = Counter()
        self.session_pairs = []

    def _check(self, method, ids, projects, expected):
        self.calls[method] += 1
        actual = set(product(projects or (), ids))
        if actual != expected:
            raise PairMismatch(method, expected, actual)
        # Do not collapse distinct project-qualified answers into one trace key.
        assert len({tid for _, tid in actual}) == len(actual)
        self.pair_counts[method] += len(actual)
        return actual

    def distinct_end_users_by_trace_ids(self, ids, projects):
        pairs = self._check("users", ids, projects, set(self.users))
        return {tid: self.users[p, tid] for p, tid in pairs}

    def trace_session_ids_by_trace_ids(self, ids, projects):
        pairs = self._check("sessions", ids, projects, set(self.sessions))
        return {tid: self.sessions[p, tid] for p, tid in pairs}

    def session_trace_ids(self, project, sid):
        self.calls["turns"] += 1
        self.session_pairs.append((project, sid))
        self.pair_counts["turns"] += 1
        return self.turns[project, sid]

    def per_trace_root_span_start_times(self, ids, projects):
        expected = {(p, t) for (p, _), tids in self.turns.items() for t in tids}
        self._check("start_times", ids, projects, expected)
        return {}  # Both turns lack a root time; exercise the pinned fallback.

    def check_calls(self):
        assert self.calls == Counter(
            users=bool(self.users),
            sessions=bool(self.sessions),
            turns=len(self.turns),
            start_times=len({p for p, _ in self.turns}),
        )
        assert Counter(self.session_pairs) == Counter(self.turns.keys())
        return dict(self.calls)


def observe(run, arm, clusters, reader, oracle, counts, *, timed):
    """Delegate cache fills on just the historical selector's manager during this call."""
    reads, statements = [], []
    manager = ErrorClusterTraces.no_workspace_objects

    class Projection(manager._queryset_class):
        def _fetch_all(self):
            if self._result_cache is not None:
                return super()._fetch_all()
            assert self.model is ErrorClusterTraces
            assert self._fields in (KEY, SESSION_KEY)
            assert self.db == "default"
            fetch = super()._fetch_all
            if timed:
                start = perf_counter_ns()
                fetch()
                elapsed = perf_counter_ns() - start
            else:
                fetch()
                elapsed = None
            # Do not keep A's first cache alive across its second SELECT.
            rows = self._result_cache
            if self._fields == SESSION_KEY:
                actual = Counter((t, s, c, p) for c, t, s, p in rows)
            else:
                actual = Counter(rows)
            assert actual == (oracle if arm == "A" else Counter(oracle.keys()))
            reads.append((self._fields, len(rows), elapsed))

    def log_statement(execute, sql, params, many, context):
        statements.append(sql)  # Do not interpolate parameters or enable debug cursors.
        return execute(sql, params, many, context)

    with (
        patch.object(manager, "_queryset_class", Projection),
        connection.execute_wrapper(log_statement),
    ):
        result = run(arm, clusters, reader)

    assert result == counts
    calls = reader.check_calls()
    fields = [KEY, SESSION_KEY] if arm == "A" else [KEY]
    assert [f for f, _, _ in reads] == fields
    assert len(statements) == len(fields)
    for sql in statements:
        assert sql.startswith("SELECT ") and 'FROM "tracer_error_cluster_traces"' in sql
        assert sql.startswith("SELECT DISTINCT ") == (arm == "B")
    ns = [elapsed for _, _, elapsed in reads]
    return {
        "read_ns": ns,
        "total_ns": sum(ns) if timed else None,
        "rows": [size for _, size, _ in reads],
        "selects": len(statements),
        "logical_calls": calls,
        "reader_pairs": dict(reader.pair_counts),
    }
