# TRACE + UPLOAD: traces each try with traceAI. Uploads results to POST
# /model-hub/experiment-runs/{run_id}/results/, then records the run
# run_harness_and_upload.py · run #1A (Claude Code) on "this dataset"
#   python run_harness_and_upload.py --workdir .
#   python run_harness_and_upload.py --workdir . --limit 1
#   python run_harness_and_upload.py --workdir . --dry-run
# Install Claude Code first: npm i -g @anthropic-ai/claude-code@2
# Each row and try gets a fresh working copy; claude runs there with the row's question.
# --dry-run reads sample_rows.jsonl and prints the upload instead of sending it.
import argparse
import concurrent.futures
import decimal
import glob
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from array import array
from datetime import datetime
from decimal import Decimal

import requests
from fi_instrumentation import register
from fi_instrumentation.fi_types import ProjectType
from opentelemetry import baggage, context

FI_BASE_URL = os.environ.get("FI_BASE_URL", "http://localhost:8000")
DATASET_ID = "d0000000-0000-4000-8000-000000000001"
EXPERIMENT_ID = "e0000000-0000-4000-8000-000000000002"  # reserved for this draft
RUN_ID = "a0000000-0000-4000-8000-000000000003"  # run #1A
RUN_LABEL = "#1A"
PROJECT_NAME = "this dataset · runs"
INPUT_COLUMN = "question"  # the task the CLI gets
TRIES = 2  # tries per row
HARNESS = "Claude Code"
HARNESS_VERSION = "2.x"
INSTALL = "npm i -g @anthropic-ai/claude-code@2"
CAPTURE = "every message and tool call, as a trace"
PARSER = "claude"  # how section 4 reads the CLI's record
RECORD_FILE = None  # the CLI's stdout stream
MODEL = "claude-sonnet-4-5"
HELPER_MODEL = None  # ANTHROPIC_SMALL_FAST_MODEL
PERMISSIONS = "edit"  # --permissions overrides it
WRAPPER_ENFORCED = False  # the CLI applies the level
MAX_TURNS = 40
TIMEOUT_S = 600  # per try
MAX_COST_USD = 1.00  # per try, checked against the try's cost
PRICE_PER_1M = {"claude-sonnet-4-5": (3, 15)}  # gateway list price in/out
# cost = tokens × PRICE_PER_1M when the CLI reports tokens, not dollars
GRACE_S = 10  # after SIGINT at the time limit, then the CLI is killed
MCP_SERVERS = {}  # no MCP servers in the recipe
ALLOWED_TOOLS = ["shell", "edit"]  # built-in tools
# claude: --allowedTools Bash,Edit,Write
INSTRUCTIONS_FILE = "CLAUDE.md"
INSTRUCTIONS_AT = "CLAUDE.md"  # where Claude Code reads it
COLLECT = ["git_diff", "final_message"]  # only these upload
EXTRA_FILES = []
HARNESS_ENV = {
}
PERMISSION_ENV = {
    "read_only": {},
    "edit": {},
    "full_auto": {},
}
CLI_ARGV = {  # per permission level
    "read_only": [
        "claude", "-p", "{task}", "--model", "claude-sonnet-4-5", "--output-format",
        "stream-json", "--verbose", "--permission-mode", "plan", "--allowedTools",
        "Bash,Edit,Write", "--disallowedTools", "WebFetch,WebSearch", "--max-turns",
        "40",
    ],
    "edit": [
        "claude", "-p", "{task}", "--model", "claude-sonnet-4-5", "--output-format",
        "stream-json", "--verbose", "--permission-mode", "acceptEdits",
        "--allowedTools", "Bash,Edit,Write", "--disallowedTools", "WebFetch,WebSearch",
        "--max-turns", "40",
    ],
    "full_auto": [
        "claude", "-p", "{task}", "--model", "claude-sonnet-4-5", "--output-format",
        "stream-json", "--verbose", "--dangerously-skip-permissions", "--allowedTools",
        "Bash,Edit,Write", "--disallowedTools", "WebFetch,WebSearch", "--max-turns",
        "40",
    ],
}
HEADERS = {
    "X-Api-Key": os.environ.get("FI_API_KEY", ""),
    "X-Secret-Key": os.environ.get("FI_SECRET_KEY", ""),
}
HERE = os.path.dirname(os.path.abspath(__file__))
SHOW_CONFIGS = False  # --dry-run prints the config files it writes


def api(method, url, *, check_redirect=True, keep_error_status=False, **kw):
    """A call to FI_BASE_URL with the keys; a redirect is refused, not followed."""
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        sys.exit(f"{method}: invalid request URL")
    call = f"{method} {path}"
    send = requests.post if method == "POST" else requests.get
    received = None

    def remember_response(response, **_):
        nonlocal received
        received = response  # Requests reads the body after the response hook

    try:
        resp = send(
            url, headers=HEADERS, timeout=60, allow_redirects=False,
            hooks={"response": remember_response}, **kw,
        )
    except requests.exceptions.InvalidJSONError:
        sys.exit(f"{call}: Out of range float values are not JSON compliant")
    except requests.exceptions.RequestException as err:
        if received is None:
            sys.exit(f"{call}: no readable reply")
        status = received.status_code
        received.close()
        decode_error = isinstance(err, requests.exceptions.ContentDecodingError)
        if check_redirect and 300 <= status < 400:
            resp = received  # the redirect diagnostic only needs the headers
        elif (keep_error_status and not 200 <= status < 300) or (
            not check_redirect and (status != 200 or decode_error)
        ):
            resp = requests.Response()  # no JSON body; let the caller refuse it
            resp.status_code = status
        elif not 200 <= status < 300:
            sys.exit(f"{call}: HTTP {status}")
        else:
            sys.exit(f"{call}: no readable reply")
    if check_redirect and 300 <= resp.status_code < 400:
        to = resp.headers.get("Location") or ""
        try:
            parts = urllib.parse.urlsplit(urllib.parse.urljoin(url, to))
            host = parts.netloc.rpartition("@")[2]  # no user:password@
            where = f"{parts.scheme}://{host}"
        except ValueError:
            where = "another address"
        sys.exit(
            f"FI_BASE_URL answered {resp.status_code} with a redirect to {where}; "
            "set FI_BASE_URL to the address it points to"
        )
    return resp


# 1. fetch_rows(): the dataset's rows
def dataset_integer(token):
    # Keep exact integer cells without changing Python's process-wide limit.
    try:
        return int(token)
    except ValueError:
        return int(decimal.Decimal(token))


def fetch_rows(live_inputs=None):
    """This dataset's rows as {"id": row id, <column name>: value}."""
    url = f"{FI_BASE_URL}/model-hub/develops/{DATASET_ID}/get-dataset-table/"
    if live_inputs is None:
        live_inputs = {}
    live_inputs.clear()
    page, total_pages = 0, 1
    first_columns = None
    while page < total_pages:
        params = {"page_size": 100, "current_page_index": page}
        resp = api("GET", url, params=params)
        resp.raise_for_status()
        result = resp.json(parse_int=dataset_integer)["result"]
        columns = result.get("column_config")
        if not isinstance(columns, list):
            sys.exit("The dataset table did not return column_config.")
        listed = []  # one entry per column; an identical repeat is skipped
        for column in columns:
            entry = [column["id"], column["name"]]
            if entry not in listed:
                listed.append(entry)
        if first_columns is not None and listed != first_columns:
            sys.exit("Dataset columns changed while reading pages; try again.")
        names, seen = {}, set()
        for column in columns:
            col_id, name = column["id"], column["name"]
            if name == "id":
                sys.exit(
                    'This dataset has a column named "id", which the runner '
                    "uses for the row id; rename the column and run again."
                )
            if col_id in names:
                if names[col_id] == name:
                    continue
                sys.exit(
                    "This dataset has one column id with two different names; "
                    "fix the column and run again."
                )
            if name in seen:
                shown = json.dumps(name, ensure_ascii=False)
                sys.exit(
                    f"This dataset has two columns named {shown}; "
                    "rename one and run again."
                )
            seen.add(name)
            names[col_id] = name
        if first_columns is None:
            first_columns = listed
        for row in result["table"]:
            row_id = str(row["row_id"])
            # Offset pages can overlap if the table changes mid-read.
            if row_id in live_inputs:
                sys.exit("Dataset rows changed while reading pages "
                         f"(repeated row {row_id}); try again.")
            values = {
                col_id: (row[col_id] or {}).get("cell_value")
                for col_id in names if col_id in row
            }
            # Native snapshots store only cells that exist.
            live_inputs[row_id] = (names, values)
            item = {name: values.get(col_id) for col_id, name in names.items()}
            item["id"] = row_id
            yield item
        total_pages = result["metadata"]["total_pages"]
        page += 1


def read_sample_rows(path="sample_rows.jsonl"):
    """--dry-run: rows from a local file, one JSON object per line."""
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def run_url(run_id, tail=""):
    return f"{FI_BASE_URL}/model-hub/experiment-runs/{run_id}/{tail}"


def saved_input_format(result):
    metadata = (result.get("version") or {}).get("metadata")
    if not isinstance(metadata, dict):
        return None, None
    kind = metadata.get("capture", metadata.get("snapshot_format"))
    if kind == "external-runner-v1":
        return kind, metadata.get("column_order")
    return kind, saved_column_names(metadata.get("columns"))


def saved_column_names(columns):
    if not isinstance(columns, list):
        return None
    names = {}
    for column in columns:
        if not isinstance(column, dict):
            return None
        col_id, name = column.get("id"), column.get("name")
        if not isinstance(col_id, str) or not isinstance(name, str):
            return None
        if col_id in names:
            return None
        names[col_id] = name
    return names


def matches_saved_input(row, live_inputs, snapshot):
    kind, names, stored = snapshot
    if kind == "external-runner-v1":
        live = {key: value for key, value in row.items() if key != "id"}
        # Exact key order rules out repeats or non-string names too.
        if not isinstance(names, list) or names != list(live):
            return False
    elif kind == "dataset-rows-v1":
        live_names, values = live_inputs[str(row["id"])]
        # The agent sees the column names in table order.
        if names is None or list(names.items()) != list(live_names.items()):
            return False
        live = {"values": values}
    else:
        return False
    # Exact keys and values: unknown shape, missing or transformed cells differ.
    return json.dumps(stored, sort_keys=True) == json.dumps(live, sort_keys=True)


def json_result(resp):
    try:
        body = json.loads(resp.content.decode("utf-8"),
                          parse_constant=reject_json_constant)
    except (ValueError, RecursionError):
        return None
    result = body.get("result") if isinstance(body, dict) else None
    return result if isinstance(result, dict) else None


def planned_pairs(items):
    if not isinstance(items, list):
        return None
    pairs = set()
    for item in items:
        if not isinstance(item, dict):
            return None
        example_id = canonical_uuid(item.get("example_id"))
        trial = item.get("trial_number")
        if not example_id or type(trial) is not int or not 1 <= trial <= 2147483647:
            return None
        pairs.add((example_id, trial))
    return pairs if len(pairs) == len(items) else None


def read_plan(run_id, dry_run=False):
    """Planned pairs, pinned inputs by live row, and the pinned version id."""
    url = run_url(run_id)
    if dry_run:
        print(f"GET {url}  # the run's planned rows and tries")
        return None, {}, None
    resp = api("GET", url)
    if not 200 <= resp.status_code < 300:  # never print FI_BASE_URL
        sys.exit(f"could not read the run's plan (HTTP {resp.status_code}); try again")
    run = json_result(resp) or {}
    plan = planned_pairs(run.get("expected_items"))
    size = run.get("plan_size")
    if plan is None or type(size) is not int or size != len(plan):
        sys.exit(f"{run_label(run_id)} did not return a complete, valid plan")
    if not plan:
        return plan, {}, None
    version_id = canonical_uuid(run.get("dataset_version_id"))
    if not version_id:
        sys.exit("The run did not return a valid dataset version id.")
    planned_ids = {example_id for example_id, _ in plan}
    return plan, read_example_ids(version_id, planned_ids), version_id


def read_example_ids(version_id, planned_ids):
    """Group planned examples from this exact version by legacy row id."""
    path = f"/model-hub/datasets/{DATASET_ID}/versions/{version_id}/"
    url = f"{FI_BASE_URL}{path}"
    examples_by_row, offset = {}, 0
    while True:
        params = {"limit": 500, "offset": offset}
        resp = api("GET", url, params=params)
        if resp.status_code == 404:
            sys.exit("The run's dataset version was not found for this dataset.")
        if not 200 <= resp.status_code < 300:
            sys.exit(
                "could not read the run's dataset version "
                f"(HTTP {resp.status_code}); try again"
            )
        page = read_items_page(resp, path, version_id=version_id)
        kind, names = saved_input_format(page)
        for item in page["items"]:
            row_id = item.get("legacy_row")
            if row_id:
                example_id = canonical_uuid(item.get("example_id"))
                if example_id in planned_ids:
                    linked = examples_by_row.setdefault(str(row_id), {})
                    linked[example_id] = (kind, names, item.get("input"))
        if not page["has_more"]:
            return examples_by_row
        offset += 500


def canonical_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        return ""
    try:
        canonical = str(uuid.UUID(value))
    except ValueError:
        return ""
    return canonical if value.lower() == canonical else ""


def run_label(run_uuid):
    return f"run {run_uuid}" if canonical_uuid(run_uuid) else "the requested run"


def run_unavailable(run_uuid):
    sys.exit(
        f"{run_label(run_uuid)} was not found for these keys, or the dataset "
        "version it ran on was deleted: check --run, or pass --rows all "
        "for a new run"
    )


RUN_ITEM_STATUSES = ("pending", "running", "completed", "failed", "skipped")


def read_items_page(resp, path, *, run_uuid=None, version_id=None):
    """Validate an entire version or history page before using its items."""
    def invalid(expected):
        sys.exit(f"GET {path}: invalid response (expected {expected})")

    try:
        text = resp.content.decode("utf-8")
        body = json.loads(
            text, parse_constant=reject_json_constant, parse_int=dataset_integer
        )
    except (ValueError, RecursionError):
        body = None
    page = body.get("result") if isinstance(body, dict) else None
    if not isinstance(page, dict):
        invalid("a result object")
    items, more = page.get("items"), page.get("has_more")
    if not isinstance(items, list) or not isinstance(more, bool):
        invalid("result.items array and result.has_more boolean")
    if run_uuid is not None:
        actual = page.get("run_id")
        if not isinstance(actual, str) or actual.lower() != run_uuid.lower():
            invalid("result.run_id matching the requested run")
    else:
        version = page.get("version")
        actual = version.get("id") if isinstance(version, dict) else None
        answer_id = canonical_uuid(actual)
        if not answer_id or answer_id != canonical_uuid(version_id):
            invalid("result.version.id matching the requested version")
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("example_id"), str):
            invalid("string result.items[].example_id")
        if not canonical_uuid(item["example_id"]):
            invalid("UUID result.items[].example_id")
        if run_uuid is not None:
            trial = item.get("trial_number")
            if type(trial) is not int:
                invalid("integer result.items[].trial_number")
            if not 1 <= trial <= 2147483647:
                invalid("result.items[].trial_number in 1..2147483647")
            if item.get("status") not in RUN_ITEM_STATUSES:
                invalid("known result.items[].status")
    return page


def read_items(run_uuid):
    """The items the run holds, from every page of its items read."""
    path = f"/model-hub/experiment-runs/{run_uuid}/items/"
    url = f"{FI_BASE_URL}{path}"
    items, offset = [], 0
    while True:
        params = {"limit": 500, "offset": offset, "max_value_bytes": 0}
        resp = api("GET", url, params=params, keep_error_status=True)
        if resp.status_code == 404:
            run_unavailable(run_uuid)
        if not 200 <= resp.status_code < 300:
            detail = " ".join(resp.text.split())
            sys.exit(f"GET {path}: {resp.status_code} {detail}".rstrip())
        page = read_items_page(resp, path, run_uuid=run_uuid)
        items += page["items"]
        if not page["has_more"]:
            return items
        offset += 500


def parse_rows(value):
    # argparse passes an empty string when --rows is present without a value.
    if isinstance(value, list):
        value = ",".join(map(str, value))
    value = str(value).strip()
    if not any(entry.strip() for entry in value.split(",")):
        sys.exit(
            "--rows needs a value: all, failed, new, or a comma-separated "
            "list of row ids or labels"
        )
    return value


def is_row_list(which):
    return which not in ("all", "failed", "new")


def row_number(row, position):
    value = row.get("n")
    if type(value) is int and value > 0:
        try:
            return str(value)
        except ValueError:  # The integer also exceeds the formatting limit.
            return str(decimal.Decimal(value))
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        if value[0] != "0":
            return value
    return str(position)


def row_names(row, n):
    """A row answers to its id, its label, its number (12) and T12."""
    names = (row.get("id"), row.get("label"), n, f"T{n}")
    return {str(x).upper() for x in names if x is not None and x != ""}


def select_named_rows(rows, which):
    wanted = {w.strip().upper() for w in which.split(",") if w.strip()}
    numbers, selected = set(), []
    for i, row in enumerate(rows, 1):
        n = row_number(row, i)
        if n in numbers:
            sys.exit(
                f"Two dataset rows have number {n}; fix or rename the column n."
            )
        numbers.add(n)
        if row_names(row, n) & wanted:
            selected.append(row)
    return selected


def wanted_pairs(plan, which, run_id):
    if which not in ("failed", "new"):
        return plan
    seen = {
        (canonical_uuid(item["example_id"]), item["trial_number"]): item["status"]
        for item in read_items(run_id)
    }
    if which == "new":
        return plan.difference(seen)
    return {pair for pair in plan if seen.get(pair) == "failed"}


def pick_rows(
    rows, which, dry_run, run_id, plan, examples_by_row, *,
    trials=TRIES, limit=None,
):
    """Select live rows and the exact (example id, try) pairs to run."""
    by_history = which in ("failed", "new")
    if by_history and not run_id:
        sys.exit(f"--rows {which} needs --run <earlier run id>")
    explicit = not by_history and which != "all"
    if dry_run:
        if by_history:
            print(f"GET {run_url(run_id, 'items/')}  # for --rows {which}")
        if explicit:
            rows = select_named_rows(rows, which)
        return [
            (r, [(r["id"], t) for t in range(1, trials + 1)])
            for r in rows[:limit]
        ]
    wanted = wanted_pairs(plan, which, run_id)
    trials_by_example = {}
    for example_id, trial in sorted(wanted):
        trials_by_example.setdefault(example_id, []).append(trial)
    entries = which.split(",") if explicit else []
    entries = [w.strip() for w in entries if w.strip()]
    names = {w.upper() for w in entries}
    matched, covered, selected = set(), set(), []
    for i, row in enumerate(rows, 1):  # positions in the full live table
        pairs = [
            (example_id, trial)
            for example_id in examples_by_row.get(row["id"], ())
            for trial in trials_by_example.get(example_id, ())
        ]
        if not pairs:
            continue
        if explicit:
            hits = row_names(row, row_number(row, i)) & names
            if not hits:
                continue
            matched.update(hits)
        selected.append((row, pairs))
        covered.update(pairs)
    if explicit:
        missing = [json.dumps(w) for w in entries if w.upper() not in matched]
        if missing:
            shown = ", ".join(missing)
            sys.exit(f"--rows did not match planned live rows: {shown}")
    elif wanted != covered:
        count = len(wanted - covered)
        noun = "try" if count == 1 else "tries"
        sys.exit(f"{run_label(run_id)} has {count} planned {noun} with no live row")
    return selected[:limit]


def check_inputs(selected, examples_by_row, live_inputs, run_id):
    for row, pairs in selected:
        snapshots = examples_by_row[row["id"]]
        for example_id in dict.fromkeys(eid for eid, _ in pairs):
            if not matches_saved_input(row, live_inputs, snapshots[example_id]):
                label = row.get("label")
                if not isinstance(label, str) or not label.strip() or (
                    label.splitlines() != [label]
                ):
                    label = row["id"]
                sys.exit(
                    f"row {label} changed since {run_label(run_id)} "
                    "was planned; start a new run"
                )


# 2. fresh_folder(row, trial): a working copy per try
def write_configs(folder):
    """The harness's own config files in a fresh folder (MCP, tools, budget)."""
    def write(rel, text):
        path = os.path.join(folder, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        if SHOW_CONFIGS:
            print(f"  wrote {rel}: {' '.join(text.split())[:240]}")

    servers = {k: {"command": v.get("command"), "args": v.get("args", [])}
               if "command" in v else v for k, v in MCP_SERVERS.items()}
    if servers:
        body = json.dumps({"mcpServers": servers}, indent=2)
        write(os.path.join(".fi", "mcp.json"), body)
    source = os.path.join(folder, INSTRUCTIONS_FILE or "")
    if INSTRUCTIONS_AT and INSTRUCTIONS_AT not in ("--read", "task", "env"):
        if INSTRUCTIONS_FILE and os.path.isfile(source):
            target = os.path.join(folder, INSTRUCTIONS_AT)
            if os.path.abspath(target) != os.path.abspath(source):
                os.makedirs(os.path.dirname(target), exist_ok=True)
                shutil.copyfile(source, target)
                if SHOW_CONFIGS:
                    print(f"  copied {INSTRUCTIONS_FILE} to {INSTRUCTIONS_AT}")


def set_writable(folder, writable):
    """Read only (wrapper): the copy is locked, so writes fail and are discarded."""
    paths = [folder]
    for root, dirs, files in os.walk(folder):
        paths += [os.path.join(root, name) for name in dirs + files]
    bits = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
    for path in paths:
        mode = os.stat(path).st_mode
        os.chmod(path, mode | stat.S_IWUSR if writable else mode & ~bits)


def fresh_folder(row, trial, workdir, permissions):
    """A fresh working copy for one try: a git worktree of the task's repo
    at start_state["commit"] when the row has one, else a copy of --workdir."""
    start = row.get("start_state")
    if isinstance(start, str):
        try:
            start = json.loads(start)
        except ValueError:
            start = None
    start = start if isinstance(start, dict) else {}
    folder = tempfile.mkdtemp(prefix=f"fi-try-{trial}-")
    if start.get("repo") and start.get("commit"):
        os.rmdir(folder)
        git = ["git", "-C", start["repo"], "worktree", "add", "--detach"]
        subprocess.run([*git, folder, start["commit"]], check=True)
    else:
        skip = shutil.ignore_patterns(".git", ".venv*", "__pycache__")
        shutil.copytree(workdir, folder, ignore=skip, dirs_exist_ok=True)
        write_configs(folder)  # part of the baseline, so not in the diff
        if shutil.which("git"):  # a baseline commit, so the diff is the try's
            quiet = {"cwd": folder, "capture_output": True}
            subprocess.run(["git", "init", "-q"], **quiet)
            subprocess.run(["git", "add", "-A"], **quiet)
            who = ["-c", "user.name=fi", "-c", "user.email=fi@localhost"]
            commit = ["commit", "-qm", "start", "--allow-empty"]
            subprocess.run(["git", *who, *commit], **quiet)
    if start.get("repo") and start.get("commit"):
        write_configs(folder)
    if WRAPPER_ENFORCED and permissions == "read_only":
        set_writable(folder, False)
    return folder


# 3. run_cli(task, folder): the CLI headless (flags from the Claude Code docs)
def cli_command(task, permissions, dry_run):
    """The headless command for one try at this permission level."""
    return [task if a == "{task}" else a for a in CLI_ARGV[permissions]]


def run_cli(task, folder, permissions, params, dry_run, traceparent=None):
    """Run the CLI in its folder: ([(arrival ns, stdout line)], error or None).
    Each line is stamped as it arrives. At TIMEOUT_S the CLI gets SIGINT (mini
    and OpenHands save their record on it), GRACE_S more, then a kill; the
    lines read so far are kept and the try is marked timed out."""
    env = {**os.environ, **PERMISSION_ENV[permissions]}
    for key, value in HARNESS_ENV.items():  # .fi/… paths live in the folder
        local = value.startswith(".fi/")
        env[key] = os.path.join(folder, value) if local else value
    env["FI_PERMISSIONS"] = permissions
    env["FI_MAX_TURNS"] = str(MAX_TURNS)
    if traceparent:  # W3C context: the CLI's own OTel spans nest here
        env["TRACEPARENT"] = traceparent
    if HELPER_MODEL:
        env["ANTHROPIC_SMALL_FAST_MODEL"] = HELPER_MODEL
    for key, value in params.items():
        env[f"FI_PARAM_{key.upper()}"] = value
    os.makedirs(os.path.join(folder, ".fi"), exist_ok=True)
    if dry_run:  # the command the real CLI would get
        print(f"  would run: {shlex.join(cli_command(task, permissions, False))}")
    try:
        proc = subprocess.Popen(
            cli_command(task, permissions, dry_run),
            cwd=folder,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as exc:
        return [], f"CLI not found: {exc.filename}"
    lines, errs = [], []

    def read_stdout():
        for line in proc.stdout:
            lines.append((time.time_ns(), line.rstrip("\n")))

    def read_stderr():
        for line in proc.stderr:
            errs.append(line)
            del errs[:-40]

    readers = [threading.Thread(target=read_stdout, daemon=True),
               threading.Thread(target=read_stderr, daemon=True)]
    for reader in readers:
        reader.start()
    error = None
    try:
        proc.wait(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        error = f"timed out after {TIMEOUT_S} s"
    for reader in readers:
        reader.join(timeout=5)
    if error is None and proc.returncode != 0:
        error = f"exit {proc.returncode}: {''.join(errs).strip()[-300:]}"
    return lines, error


# 4. Spans with the baton: every message and tool call, as a trace
CAP = 2000  # attribute text cap


def txt(value):
    """Attribute text: strings as they are, anything else as JSON."""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value)


def step(kind, name, start, end=None, error=None, **attrs):
    """One step (kind llm | tool | agent): ns times, attributes, children."""
    attrs = {
        k: txt(v)[:CAP] if isinstance(v, (str, dict, list)) else v
        for k, v in attrs.items()
        if v is not None
    }
    end = end or start
    return {"kind": kind, "name": name, "start": start, "end": end,
            "attrs": attrs, "children": [], "error": error}


def parsed(steps, final=None, cost=None, tokens=None, error=None):
    """What a parser returns for one try."""
    return {"steps": steps, "final": final, "cost_usd": cost,
            "tokens": tokens or {}, "error": error}


def iso_ns(value, fallback):
    """An ISO-8601 time as epoch ns (a naive time is local time)."""
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return fallback
    if when.tzinfo is None:
        when = when.astimezone()
    return int(when.timestamp() * 1e9)


def sec_ns(value, fallback):
    """Unix seconds as epoch ns."""
    try:
        return int(float(value) * 1e9)
    except (TypeError, ValueError):
        return fallback


def records(lines):
    """[(arrival ns, line)] → [(arrival ns, event)]; non-JSON lines skipped."""
    out = []
    for at, line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            out.append((at, event))
    return out


def read_json(path):
    """A record file the CLI wrote, or None (not written: killed, crashed)."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def unmatched(open_calls):
    """Calls with no result: the try ended first (time limit, max turns)."""
    for s in open_calls.values():
        s["error"] = s["error"] or "no result (try ended first)"


def tail(lines):
    """The stdout tail, never only its last line (the fallback output)."""
    text = "\n".join(line for _, line in lines).strip()
    return text[-CAP:] or None


def first_at(lines):
    """When the first stdout line arrived (the start of the first turn)."""
    return lines[0][0] if lines else time.time_ns()


def usd(value):
    """Dollars: 2 significant figures, at least 3 decimals below $0.10."""
    if value >= 0.1:
        return "$" + f"{value:.2f}"
    digits = max(3, 1 - math.floor(math.log10(value))) if value > 0 else 3
    return "$" + f"{value:.{digits}f}"


def token_cost(tokens):
    """Dollars from tokens × the gateway price of MODEL (USD per 1M tokens)."""
    price = PRICE_PER_1M.get(MODEL)
    used_in = tokens.get("input_tokens") or 0
    used_out = tokens.get("output_tokens") or 0
    if not price or not (used_in or used_out):
        return None
    return round((used_in * price[0] + used_out * price[1]) / 1e6, 6)


def emit(tracer, steps):
    """Steps → spans under the current span, each with its own start and end."""
    for s in steps:
        attrs = {"fi.step.kind": s["kind"], **s["attrs"]}
        if s["error"]:
            attrs["error.message"] = s["error"]
        with tracer.start_as_current_span(
            s["name"], attributes=attrs, start_time=s["start"], end_on_exit=False
        ) as span:
            emit(tracer, s["children"])
        span.end(end_time=max(s["end"], s["start"]))


def show(steps, depth=1):
    """--dry-run: the parsed steps, nested, with each step's duration."""
    for s in steps:
        ms = (max(s["end"], s["start"]) - s["start"]) // 1_000_000
        error = f" · {s['error']}" if s["error"] else ""
        print(f"  {'  ' * depth}{s['name']} · {ms} ms{error}")
        show(s["children"], depth + 1)


def parse_try(lines, folder):
    """Claude Code stream-json: model turns, their tool calls and sub-agents
    (a Task call nests the sub-agent's own turns)."""
    steps, calls, agents = [], {}, {}
    final, cost, tokens, error = None, None, {}, None
    prev = first_at(lines)
    for at, event in records(lines):
        kind = event.get("type")
        if kind == "assistant":
            message = event.get("message") or {}
            agent = agents.get(event.get("parent_tool_use_id"))
            turn = step("llm", "model turn", prev, at,
                        **{"llm.model": message.get("model") or MODEL})
            (agent["children"] if agent else steps).append(turn)
            for block in message.get("content") or []:
                if block.get("type") == "text":
                    final = block.get("text") or final
                    turn["attrs"]["output"] = txt(final)[:CAP]
                if block.get("type") != "tool_use":
                    continue
                name, args = block.get("name") or "tool", block.get("input") or {}
                if name == "Task":
                    title = f"sub-agent {args.get('subagent_type') or 'general'}"
                    s = step("agent", title, at, **{"tool.input": args})
                    agents[block.get("id")] = s
                else:
                    s = step("tool", f"tool {name}", at,
                             **{"tool.name": name, "tool.input": args})
                calls[block.get("id")] = s
                turn["children"].append(s)
        elif kind == "user":
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                s = calls.pop(block.get("tool_use_id"), None)
                if s:
                    s["end"] = at
                    s["attrs"]["tool.output"] = txt(block.get("content"))[:CAP]
                    if block.get("is_error"):
                        s["error"] = txt(block.get("content"))[:300] or "tool error"
        elif kind == "result":
            final = event.get("result") or final
            cost = event.get("total_cost_usd")
            usage = event.get("usage") or {}
            tokens = {k: usage.get(k) for k in ("input_tokens", "output_tokens")}
            if event.get("is_error"):
                error = event.get("subtype") or "error"
        prev = at
    unmatched(calls)
    if cost is None:
        cost = token_cost(tokens)
    return parsed(steps, final, cost, tokens, error)


# 5. collect(folder): only the artifacts in COLLECT
def collect(folder, lines, final, permissions):
    """The try's artifacts: git diff (without .fi/), final message, log, files."""
    out = {}
    locked = WRAPPER_ENFORCED and permissions == "read_only"
    if "git_diff" in COLLECT and shutil.which("git") and not locked:
        quiet = {"cwd": folder, "capture_output": True, "text": True}
        skip = [":!.fi", ":!.aider*"]  # the record files, not the try's work
        subprocess.run(["git", "add", "-A", "--", ".", *skip], **quiet)
        diff = subprocess.run(["git", "diff", "--cached"], **quiet)
        out["git_diff"] = diff.stdout or None
    elif "git_diff" in COLLECT:
        out["git_diff"] = None  # read only: writes were discarded
    if "final_message" in COLLECT:
        out["final_message"] = final
    if "log" in COLLECT:
        out["log"] = "\n".join(line for _, line in lines)[-20000:]
    if "files" in COLLECT:
        found = {}
        for pattern in EXTRA_FILES:
            for path in glob.glob(os.path.join(folder, pattern)):
                with open(path, encoding="utf-8", errors="replace") as f:
                    found[os.path.relpath(path, folder)] = f.read()[:20000]
        out["files"] = found
    return out


def run_try(tracer, row, trial, args, params, example_id):
    """One row and try in one span with the baton fi.run_id / fi.row_id / fi.trial."""
    task = str(row.get(INPUT_COLUMN) or "")
    if INSTRUCTIONS_AT == "task" and INSTRUCTIONS_FILE:
        path = os.path.join(args.workdir, INSTRUCTIONS_FILE)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                task = f.read().strip() + "\n\n" + task
    ctx = baggage.set_baggage("fi.run_id", args.run)
    ctx = baggage.set_baggage("fi.row_id", row["id"], context=ctx)
    ctx = baggage.set_baggage("fi.trial", str(trial), context=ctx)
    token = context.attach(ctx)
    attrs = {"fi.run_id": args.run, "fi.row_id": row["id"], "fi.trial": trial}
    attrs.update({"fi.harness": f"{HARNESS} {HARNESS_VERSION}".strip()})
    attrs.update({"fi.capture": CAPTURE, "fi.permissions": args.permissions})
    started = time.time()
    folder = fresh_folder(row, trial, args.workdir, args.permissions)
    with tracer.start_as_current_span("row", attributes=attrs) as span:
        ids = span.get_span_context()
        trace_id = format(ids.trace_id, "032x")
        traceparent = f"00-{trace_id}-{ids.span_id:016x}-01"
        lines, error = run_cli(
            task, folder, args.permissions, params, args.dry_run, traceparent
        )
        parsed = parse_try(lines, folder)  # before the folder goes
        emit(tracer, parsed["steps"])
        result = {
            "example_id": example_id,
            "trial": trial,
            "output": parsed["final"],
            "error": error or parsed["error"],
            "trace_id": trace_id,
            "cost_usd": parsed["cost_usd"],
        }
        validate_try_output(result)
        cost = result["cost_usd"]
        if cost is not None:
            span.set_attribute("fi.cost_usd", cost)
    context.detach(token)
    final = result["output"]
    if args.dry_run:
        print(f"  steps, parsed ({PARSER}):")
        show(parsed["steps"])
        print(f"  final: {txt(final)[:72]!r}")
        spent = "—" if cost is None else usd(cost)
        print(f"  cost: {spent} · tokens {parsed['tokens']}")
    result["artifacts"] = collect(folder, lines, final, args.permissions)
    set_writable(folder, True)
    shutil.rmtree(folder, ignore_errors=True)
    if cost is not None and cost > MAX_COST_USD and not result["error"]:
        result["error"] = f"stopped at the cost cap {usd(MAX_COST_USD)} per try"
    result["latency_ms"] = int((time.time() - started) * 1000)
    print(f"{row['id']} try {trial}: {'error' if result['error'] else 'ok'}")
    return result


# 6. upload(results): POST …/experiment-runs/{run_id}/results/, then …/record/
def contains_non_finite(value):
    """Check numbers before stringifying, coercing or cutting a value short."""
    todo, seen = [value], {}
    while todo:
        value = todo.pop()
        if isinstance(value, float) and not math.isfinite(value):
            return True
        if isinstance(value, Decimal) and not value.is_finite():
            return True
        if not isinstance(value, (dict, list, tuple, set, frozenset, array)):
            continue
        if id(value) in seen:
            continue
        seen[id(value)] = value
        if isinstance(value, dict):  # use the pairs JSON serializes
            for key, item in value.items():
                todo.extend((key, item))
        else:
            todo.extend(value)
    return False


def validate_try_output(result):
    """Reject non-finite values and normalize the reported cost per try."""
    cost, bad_cost = result.get("cost_usd"), False
    if cost is not None:
        try:
            cost = math.nan if contains_non_finite(cost) else float(cost)
        except (TypeError, ValueError, OverflowError):
            result["error"] = result["error"] or "cost_usd is not a number"
            cost = None
        bad_cost = cost is not None and not math.isfinite(cost)
        result["cost_usd"] = None if bad_cost else cost
    if bad_cost or any(
        contains_non_finite(result.get(key)) for key in ("output", "end_state")
    ):
        result.update(output=None, error="output contains a non-finite number")
        if "end_state" in result:
            result["end_state"] = None


def item_of(result):
    """One try as the results route reads it."""
    failed = bool(result["error"])
    return {
        "example_id": result["example_id"],
        "trial_number": result["trial"],
        "receipt_key": f"{result['example_id']}:{result['trial']}",
        "status": "failed" if failed else "completed",
        "output": result["output"],
        "error": result["error"] if failed else None,
        "trace_id": result["trace_id"],
        "latency_ms": result["latency_ms"],
        "cost": result["cost_usd"],
    }


def create_retry(source_run, version_id, jobs):
    """A failed result is terminal; give the retry its own pinned plan."""
    run_id = str(uuid.uuid4())
    expected = [
        {"example_id": example_id, "trial_number": trial}
        for _, trial, example_id in jobs
    ]
    body = {
        "run_id": run_id,
        "dataset_version_id": version_id,
        "expected_items": expected,
        "experiment_id": EXPERIMENT_ID,
        "metadata": {"retry_of_run_id": source_run},
    }
    url = f"{FI_BASE_URL}/model-hub/experiment-runs/"
    resp = api("POST", url, json=body, check_redirect=False)
    error = f"could not create a retry for {run_label(source_run)}"
    if resp.status_code != 200:
        sys.exit(f"{error} (HTTP {resp.status_code})")
    created = json_result(resp) or {}
    if (
        canonical_uuid(created.get("id")) != run_id
        or canonical_uuid(created.get("dataset_version_id")) != version_id
        or canonical_uuid(created.get("experiment_id")) != EXPERIMENT_ID.lower()
        or created.get("status") != "draft"
        or planned_pairs(created.get("expected_items")) != planned_pairs(expected)
    ):
        sys.exit(f"{error} (invalid response)")
    print(f"retrying {run_label(source_run)} as {run_label(run_id)}")
    return run_id


def upload(results, run_id, dry_run=False):
    """POST in batches of 100 (the route's limit), then record the run."""
    url = run_url(run_id, "results/")
    record = (
        f"{FI_BASE_URL}/model-hub/experiments/v2/{EXPERIMENT_ID}"
        f"/runs/{run_id}/record/"
    )
    items = [item_of(r) for r in results]
    batches = [items[i : i + 100] for i in range(0, len(items), 100)]
    for n, batch in enumerate(batches, start=1):
        body = {"items": batch}
        if dry_run:
            print(f"POST {url}")
            print(json.dumps(body, indent=2, allow_nan=False))
            continue
        resp = api("POST", url, json=body, check_redirect=False)
        confirm_batch(resp, run_id, batch, n, len(batches))
        print(f"uploaded batch {n} of {len(batches)}")
    if dry_run:
        print(f"POST {record}")
        return
    resp = api("POST", record, json={}, check_redirect=False)
    confirm_record(resp, run_id)


def main():
    parser = argparse.ArgumentParser(
        description="Run #1A (Claude Code) and upload it."
    )
    add = parser.add_argument
    add("--workdir", default=".", help="the folder each try copies")
    add(
        "--run", default=RUN_ID, help="the run containing the plan",
    )
    add(
        "--rows", nargs="?", const="", type=parse_rows, default="all",
        help="all|failed|new|id-or-label,… (failed retries in a new run)",
    )
    add("--limit", type=int, default=None, help="first N rows")
    add(
        "--trials", type=int, default=TRIES, help="tries per row in --dry-run",
    )
    add("--concurrency", type=int, default=1, help="tries at a time")
    add("--max-cost-usd", type=float, default=None, help="stop the run at $X")
    add("--timeout-s", type=int, default=None, help="seconds per try")
    add("--param", action="append", default=[], help="key=value for the CLI")
    add("--permissions", default=PERMISSIONS, choices=list(CLI_ARGV))
    add("--fail-under", type=float, default=None, help="exit 1 below this pass rate")
    add("--dry-run", action="store_true", help="no upload: print what would be sent")
    args = parser.parse_args()
    global TIMEOUT_S, SHOW_CONFIGS
    TIMEOUT_S = args.timeout_s or TIMEOUT_S
    SHOW_CONFIGS = args.dry_run
    params = dict(p.split("=", 1) for p in args.param if "=" in p)
    if not args.dry_run and not (HEADERS["X-Api-Key"] and HEADERS["X-Secret-Key"]):
        sys.exit("Set FI_API_KEY and FI_SECRET_KEY in this shell first.")
    live_inputs = {}
    if args.dry_run:
        rows = read_sample_rows()
    else:
        rows = list(fetch_rows(live_inputs))
    if is_row_list(args.rows):  # refuses two rows with one number
        select_named_rows(rows, args.rows)
    plan, examples_by_row, version_id = read_plan(args.run, args.dry_run)
    selected = pick_rows(
        rows, args.rows, args.dry_run, args.run, plan, examples_by_row,
        trials=args.trials, limit=args.limit,
    )
    if plan is not None:
        check_inputs(selected, examples_by_row, live_inputs, args.run)
    jobs = [
        (row, trial, example_id)
        for row, pairs in selected for example_id, trial in pairs
    ]
    trace_provider = register(
        project_type=ProjectType.EXPERIMENT,
        project_name=PROJECT_NAME,
        project_version_name=RUN_LABEL,
    )
    tracer = trace_provider.get_tracer("run_harness_and_upload")
    who = f"{HARNESS} · {MODEL} · {args.permissions}"
    if args.dry_run:
        print(f"{who} · {len(selected)} rows × {args.trials} tries")
    else:
        print(f"{who} · {len(selected)} rows · {len(jobs)} planned tries")
    results, spent = [], 0.0
    with concurrent.futures.ThreadPoolExecutor(args.concurrency) as pool:
        for i in range(0, len(jobs), args.concurrency):
            if args.max_cost_usd is not None and spent >= args.max_cost_usd:
                print(f"stopped at the cost cap {usd(args.max_cost_usd)}")
                break
            if i == 0 and not args.dry_run and args.rows == "failed":
                args.run = create_retry(args.run, version_id, jobs)
            batch = jobs[i : i + args.concurrency]
            futures = [
                pool.submit(run_try, tracer, row, t, args, params, example_id)
                for row, t, example_id in batch
            ]
            for f in futures:
                result = f.result()
                validate_try_output(result)
                results.append(result)
                spent += result["cost_usd"] or 0.0
    trace_provider.force_flush()
    if results:
        upload(results, args.run, dry_run=args.dry_run)
        if not args.dry_run:
            acknowledge_upload(args.run)
    else:
        print("No results to upload.")
    ok = [r for r in results if not r["error"]]
    rate = len(ok) / len(results) if results else 0.0
    print(f"pass rate {rate:.2f}")
    if args.fail_under is not None and rate < args.fail_under:
        sys.exit(f"pass rate {rate:.2f} is below --fail-under {args.fail_under}")


def reject_json_constant(value):
    raise ValueError(f"Not a JSON number: {value}")


def upload_reply(resp):
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"
    try:
        text = (resp.content or b"").decode("utf-8", errors="strict")
        body = json.loads(text, parse_constant=reject_json_constant)
    except (ValueError, RecursionError):
        return None, "the reply is not JSON"
    result = body.get("result") if isinstance(body, dict) else None
    if not isinstance(result, dict):
        return None, "the reply is missing result"
    return result, None


def run_ack_error(run_uuid, acknowledged_id, field):
    if not isinstance(acknowledged_id, str):
        return f"the reply is missing {field}"
    if acknowledged_id.lower() != run_uuid.lower():
        return "the reply names another run"
    return None


def batch_ack_error(result, run_uuid, batch):
    run = result.get("run")
    if not isinstance(run, dict):
        return "the reply is missing result.run"
    why = run_ack_error(run_uuid, run.get("id"), "result.run.id")
    if why:
        return why
    items = result.get("items")
    if not isinstance(items, list):
        return "the reply is missing result.items"
    ack = set()
    for item in items:
        example = item.get("example_id") if isinstance(item, dict) else None
        if not isinstance(example, str):
            return "the reply is missing result.items[].example_id"
        trial = item.get("trial_number")
        if type(trial) is not int:
            return "the reply is missing result.items[].trial_number"
        ack.add((example.lower(), trial))
    sent = {(i["example_id"].lower(), i["trial_number"]) for i in batch}
    if len(items) != len(batch) or ack != sent:
        count = len(items) if len(items) > len(batch) else len(ack & sent)
        return f"the reply acknowledges {count} of {len(batch)} tries"
    return None


def confirm_batch(resp, run_uuid, batch, n, total):
    if resp.status_code == 409:  # e.g. a finished try sent again
        try:
            body = resp.json()
        except (ValueError, RecursionError):
            body = None
        message = body.get("message") if isinstance(body, dict) else None
        reason = " ".join(message.split()) if isinstance(message, str) else ""
        reason = reason or "conflict"
        sys.exit(
            f"run {run_uuid} did not take batch {n} of {total}: {reason}; "
            "omit --run for a new run, or pass --rows failed --run "
            f"{run_uuid} to retry its failed rows"
        )
    result, why = upload_reply(resp)
    why = why or batch_ack_error(result, run_uuid, batch)
    if why:
        sys.exit(
            f"run {run_uuid} did not acknowledge batch {n} of {total} ({why}); "
            "nothing was recorded and no receipt was written"
        )


def confirm_record(resp, run_uuid):
    result, why = upload_reply(resp)
    if not why:
        why = run_ack_error(run_uuid, result.get("run_id"), "result.run_id")
        if not why and result.get("recorded") is not True:
            why = "the reply is missing result.recorded"
    if why:
        sys.exit(
            f"run {run_uuid} was not confirmed as recorded ({why}); "
            "no receipt was written"
        )


def acknowledge_upload(uploaded_run_id):
    path = os.environ.get("FI_UPLOADED_RUN_FILE")
    if path:
        with open(path, "w", encoding="utf-8") as uploaded:
            uploaded.write(f"{uploaded_run_id}\n")


if __name__ == "__main__":
    main()
