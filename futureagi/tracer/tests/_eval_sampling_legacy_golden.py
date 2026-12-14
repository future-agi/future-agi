"""T2 byte oracle for unmarked (legacy) sampling SQL.

The reference is a 500x9 table of digests of synthetic, seeded statements and
parameters. No customer data is involved. Run the two halves in *separate*
processes:

* ``write_golden(path)`` on a clean commit that is already on dev (the base);
* ``check_golden(path)`` on any candidate.

A candidate can never write its own reference: its HEAD is not on dev.

Refreshing the reference (after a dev change that legitimately alters legacy
sampling SQL) is its own pull request whose diff is only the fixture. Generate
it in CI or a sandbox, never on a laptop, with::

    SAMPLING_BASE_GOLDEN_OUT=tracer/tests/fixtures/eval_sampling_legacy.json \
    SAMPLING_GOLDEN_REASON="<why>" SAMPLING_GOLDEN_CHANGED_BY="<dev PR>" \
    pytest tracer/tests/_eval_sampling_legacy_golden.py::test_export_reference_on_clean_base

The PR body names which digests changed and why; it is gated like a behaviour
change.
"""

import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.services.eval_tasks.sampling.policy import policy_version, validate_policy
from tracer.services.eval_tasks.sampling.query import SamplingQuery, live_scan_windows

INITIAL_BASE = "757330cacff2f66c2284d447669b81504d1926d0"
REFRESH_COMMAND = "pytest tracer/tests/_eval_sampling_legacy_golden.py::test_export_reference_on_clean_base"
SNAPSHOT = datetime(2025, 7, 10, 12, tzinfo=UTC)
PROJECT = "c721f100-7cc1-4959-bddd-e65da4a9a902"
KINDS = (
    "members",
    "rows",
    "member_rows",
    "preview",
    "live_member_decisions",
    "live_session_candidates",
    "live_session_rows",
    "current_rows",
    "live_scan_windows",
)


def digest(index, kind):
    live = kind.startswith("live_") or (
        kind in ("preview", "rows", "current_rows") and index % 2 == 1
    )
    row_type = (
        "sessions"
        if kind.startswith("live_session_")
        else ("spans", "traces", "sessions")[index % 3]
    )
    units = {
        "spans": ("span", "trace", "session", "user", "attribute"),
        "traces": ("trace", "session", "user", "attribute"),
        "sessions": ("session", "user", "attribute"),
    }[row_type]
    unit = units[(index // 3) % len(units)]
    op = ("in", "not_in", "exists", "missing", "gt", "gte", "lt", "lte")[index % 8]
    key = ("input.value", 'x."é"', "account_id", "k")[index % 4]
    ref = {"key": key, "source": ("span", "metadata", "resource")[(index // 5) % 3]}
    pred = {
        **ref,
        "op": op,
        "values": []
        if op in ("exists", "missing")
        else [index, str(index)]
        if op in ("in", "not_in")
        else [index],
    }
    raw = {
        "version": 1,
        "sampling_unit": unit,
        "mode": "live" if live else "closed",
        "window": {
            "start": (SNAPSHOT - timedelta(days=2, seconds=index)).isoformat(),
            "end": None if live else (SNAPSHOT - timedelta(hours=1)).isoformat(),
        },
        "missing_id": "row" if index % 2 else "exclude",
        "group_by": [ref] if index % 3 else [],
        "strata": [{"name": "first", "filters": [pred], "rate": (index % 10) * 10}],
        "default": {"rate": 20} if live else {"target_n": index},
    }
    if unit == "attribute":
        raw["unit_attribute"] = ref
    if index % 2:
        raw.update(
            coordination="project",
            panel=f"panel-{index % 4}",
            prn_start=(index % 4) * 25,
        )
    filters = (
        {
            "filters": [
                {
                    "column_id": "total_cost",
                    "filter_config": {
                        "filter_type": "number",
                        "filter_op": "greater_than",
                        "filter_value": 0.2,
                    },
                }
            ]
        }
        if row_type == "sessions" and index % 2
        else {}
    )
    task = SimpleNamespace(row_type=row_type, project_id=PROJECT, filters=filters)
    clean = validate_policy(raw, now=SNAPSHOT, row_type=row_type)
    version = policy_version(
        clean, row_type=row_type, project_id=PROJECT, filters=filters
    )
    query = SamplingQuery(task, clean, version, SNAPSHOT)
    ids = ["08f08220-e87d-4cc5-be6a-ae5dba990857"]
    units_page = [f"{unit}:{ids[0]}"]
    if kind == "live_scan_windows":
        # Dev's discovery SQL has no separate compile method. Capture the
        # actual legacy dispatch boundary without executing the statement.
        with patch(
            "tracer.services.eval_tasks.sampling.query.stream_query", return_value=()
        ) as read:
            list(
                live_scan_windows(task, clean, SNAPSHOT, SNAPSHOT - timedelta(hours=1))
            )
            sql, params = read.call_args.args
    else:
        build = {
            "members": query.members,
            "rows": query.rows,
            "member_rows": lambda: query.rows(unit_ids=units_page),
            "preview": query.preview,
            "live_member_decisions": lambda: query.live_member_decisions(units_page),
            "live_session_candidates": lambda: query.live_session_candidates(SNAPSHOT),
            "live_session_rows": lambda: query.live_session_rows(ids),
            "current_rows": lambda: query.current_rows(ids),
        }[kind]
        sql, params = build()
    # Include parameter types: tuple and list are distinct native bindings.
    return hashlib.sha256(
        json.dumps(
            [sql, sorted((k, repr(v)) for k, v in params.items()), version, clean],
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def write_golden(path, *, reason="", changed_by=""):
    # Resolve against the imported implementation, not the caller's cwd.
    import tracer.services.eval_tasks.sampling.query as source

    root = Path(source.__file__).resolve().parents[5]
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    if _git(root, "diff", "--quiet", "HEAD", "--").returncode != 0:
        raise ValueError("The reference must come from a clean tree.")
    dev = os.environ.get("SAMPLING_GOLDEN_DEV_REF", "origin/dev")
    if _git(root, "merge-base", "--is-ancestor", head, dev).returncode != 0:
        raise ValueError(
            f"The reference must come from a commit already on {dev}, not a candidate."
        )
    previous = None
    target = Path(path)
    if target.exists():
        previous = json.loads(target.read_text()).get("base")
    rows = [[digest(i, k) for k in KINDS] for i in range(500)]
    header = {
        "base": head,
        "previous_base": previous,
        "reason": reason,
        "changed_by": changed_by,
        "inputs": "synthetic seeded corpus; no customer data",
    }
    target.write_text(json.dumps({**header, "kinds": KINDS, "rows": rows}) + "\n")


def check_golden(path):
    reference = json.loads(Path(path).read_text())
    base = reference.get("base", "?")
    assert reference["kinds"] == list(KINDS) and len(reference["rows"]) == 500
    differing = [
        (i, kind)
        for i, row in enumerate(reference["rows"])
        for kind, expected in zip(KINDS, row, strict=True)
        if digest(i, kind) != expected
    ]
    assert not differing, (
        f"{len(differing)} legacy sampling SQL digest(s) differ from the reference "
        f"generated on dev {base}: {differing[:20]}. If a dev change altered legacy "
        f"SQL on purpose, refresh the reference in its own PR from a clean dev "
        f"commit (see this module's docstring): {REFRESH_COMMAND}"
    )


@pytest.mark.django_db
def test_export_reference_on_clean_base():
    """Explicit node only: this underscored helper isn't collected in normal CI."""
    write_golden(
        os.environ["SAMPLING_BASE_GOLDEN_OUT"],
        reason=os.environ.get("SAMPLING_GOLDEN_REASON", ""),
        changed_by=os.environ.get("SAMPLING_GOLDEN_CHANGED_BY", ""),
    )
