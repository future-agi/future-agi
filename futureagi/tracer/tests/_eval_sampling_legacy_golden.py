"""T2 byte oracle. Run the same corpus in two *separate* Django processes.

Use write_golden(path) on pristine dev 757330c, then check_golden(path) on
its candidate. Only digests of synthetic statements/parameters leave either
process. Do not regenerate the reference from candidate code. This helper
neither connects to ClickHouse nor uses the candidate's imports on the base.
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

BASE = "757330cacff2f66c2284d447669b81504d1926d0"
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


def write_golden(path):
    # Resolve against the imported implementation, not the caller's cwd.
    import tracer.services.eval_tasks.sampling.query as source

    root = Path(source.__file__).resolve().parents[5]
    head = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    if head != BASE:
        raise ValueError(f"The reference must come from clean dev {BASE}.")
    subprocess.run(
        ["git", "-C", str(root), "diff", "--quiet", "HEAD", "--"], check=True
    )
    rows = [[digest(i, k) for k in KINDS] for i in range(500)]
    with Path(path).open("x") as out:
        json.dump({"base": BASE, "kinds": KINDS, "rows": rows}, out)


def check_golden(path):
    reference = json.loads(Path(path).read_text())
    assert reference["base"] == BASE and reference["kinds"] == list(KINDS)
    assert len(reference["rows"]) == 500
    for i, row in enumerate(reference["rows"]):
        for kind, expected in zip(KINDS, row, strict=True):
            assert digest(i, kind) == expected, (i, kind)


@pytest.mark.django_db
def test_export_reference_on_clean_base():
    """Explicit node only: this underscored helper isn't collected in normal CI."""
    write_golden(os.environ["SAMPLING_BASE_GOLDEN_OUT"])
