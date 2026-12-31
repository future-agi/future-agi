// Python snippets for `Your code` (R4-SPEC D20, D23; lane Ra). Pure.
//
//   traceUploadScript({entry, ids}) → run_and_upload.py   (complete file)
//   traceUploadSteps → [{n, title, lang, code, status, …}]
// (dataset integration FE-0: the serve_agent.py / connect generators are removed; the
// Your code card that reached this file is absent until FE-1 replaces it.)
//
// The framework parts come from catalog.js (`instrument`, `agent`); the ids
// (dataset, reserved experiment / run, label, input column, tries) from the
// drawer. Every file runs top to bottom: nothing is left for the user to
// define except `--agent file.py:variable` on the command line.
import {
  FI_BASE_URL,
  RUNNER_FILES,
  UPLOAD_ROUTES,
  agentSlug,
  runnerCommand,
  commentLines,
  firstRow,
  lit,
  maskSecret,
} from "./lines";
import {
  agentExampleStep,
  installKeysStep,
  runWatchStep,
  sandboxStep,
} from "./runLocal";

export const PY_FILE = RUNNER_FILES.python;

// IT-R4 G1 P2: the framework's own packages, so step 2 installs what the
// agent imports (`langgraph langchain-openai` for LangGraph).
export const FRAMEWORK_PIP = Object.freeze({
  langgraph: ["langgraph", "langchain-openai"],
  // the sample builds its agent with langgraph.prebuilt (L3 G4 C4)
  langchain: ["langchain", "langgraph", "langchain-openai"],
  llamaindex: ["llama-index"],
  crewai: ["crewai"],
  openai_agents: ["openai-agents"],
  google_adk: ["google-adk"],
  autogen: ["autogen-agentchat", "autogen-ext[openai]"],
  smolagents: ["smolagents"],
  dspy: ["dspy"],
  haystack: ["haystack-ai"],
  pydantic_ai: ["pydantic-ai"],
  agno: ["agno"],
  strands: ["strands-agents"],
  claude_agent_sdk: ["claude-agent-sdk"],
  ag2: ["ag2[openai]"],
});

/** A pip package as one shell word: extras are quoted (zsh globs `[`). */
export const pipWord = (p) => (/[[\]]/.test(p) ? `"${p}"` : p);

/**
 * The tracing packages a generated Python file needs (S3): the traceAI
 * package (it brings fi-instrumentation-otel), else fi-instrumentation-otel
 * (the file imports fi_instrumentation) plus the framework's own
 * OpenTelemetry instrumentor (Agno: openinference-instrumentation-agno).
 */
export function pyTracePackages(entry) {
  const pip = String(instrumentFor(entry)?.pip ?? "").trim();
  const traceAI = /^traceAI-/i.test(pip);
  const out = traceAI ? [] : ["fi-instrumentation-otel"];
  if (pip && pip !== "fi-instrumentation-otel") out.push(pip);
  return out;
}

/**
 * Packages to install for an entry (Trace + upload + the framework), as
 * shell words (extras quoted). `framework: false` when a requirements.txt
 * brings the framework (CI).
 */
export function pipPackages(entry, { framework = true } = {}) {
  const pkgs = ["futureagi", ...pyTracePackages(entry), "requests"];
  (framework ? FRAMEWORK_PIP[entry?.id] ?? [] : []).forEach((p) => {
    if (!pkgs.includes(p)) pkgs.push(p);
  });
  return pkgs.map(pipWord).join(" ");
}

/**
 * OTel frameworks whose catalog entry has no instrument line: the line
 * from the framework's own OpenTelemetry docs (doc URL in `doc`).
 */
export const OTEL_INSTRUMENT = Object.freeze({
  // Strands: hand it the Future AGI provider (StrandsTelemetry() alone
  // builds its own provider, so its spans would miss the run).
  strands: {
    import: "from strands.telemetry import StrandsTelemetry",
    call: "StrandsTelemetry(tracer_provider=trace_provider)",
  },
  agno: {
    pip: "openinference-instrumentation-agno",
    import: "from openinference.instrumentation.agno import AgnoInstrumentor",
    call: "AgnoInstrumentor().instrument(tracer_provider=trace_provider)",
    doc: "https://docs.agno.com/observability/overview",
  },
});
export const instrumentFor = (entry) =>
  OTEL_INSTRUMENT[entry?.id] ?? entry?.instrument ?? null;

const isTraceAI = (entry) => entry?.badge === "auto";
const isOtelPreview = (entry) => entry?.badge === "otel_preview";
const isManual = (entry) => entry?.custom === true;

/** The instrument lines `{imports: [], calls: []}` for the script. */
function instrumentOf(entry) {
  const ins = instrumentFor(entry);
  if (isTraceAI(entry) && ins?.import && ins?.call)
    return { imports: [ins.import], calls: [ins.call] };
  if (isOtelPreview(entry) && ins?.import && ins?.call)
    return {
      imports: [ins.import],
      calls: [...(ins.doc ? [`# ${ins.doc}`] : []), ins.call],
    };
  return { imports: [], calls: [] };
}

/** `# check: …` lines for entries whose call no example runs (D23). */
function checkLines(entry, indent = "") {
  const a = entry?.agent;
  if (!a?.check) return [];
  return commentLines(
    `check: ${entry.name} call from ${a.source}; not run by an example`,
    { indent },
  );
}

/** A Python list literal of names (one line). */
function pyList(names = [], indent = "") {
  const one = `[${names.map((n) => lit(n)).join(", ")}]`;
  if (one.length + indent.length + 16 <= 88) return one;
  return `[\n${names.map((n) => `${indent}    ${lit(n)},`).join("\n")}\n${indent}]`;
}

/** The suite's tools that change state (everything but lookups / search). */
export const sideEffectTools = (tools = []) =>
  tools.filter((t) => !/^(lookup|search)_/.test(t));

const OTEL_NOTE =
  "No traceAI package verified: this framework emits OpenTelemetry itself. Check the spans of one row before a full run.";

/** The standard library the runner imports (sorted with the entry's own). */
const PY_STD_IMPORTS = Object.freeze([
  "from array import array",
  "from decimal import Decimal",
  "import argparse",
  "import concurrent.futures",
  "import contextlib",
  "import contextvars",
  "import copy",
  "import datetime",
  "import decimal",
  "import hashlib",
  "import importlib.util",
  "import inspect",
  "import json",
  "import math",
  "import os",
  "import sys",
  "import threading",
  "import time",
  "import urllib.parse",
  "import uuid",
]);

/** Every keyed call goes through api(): the keys go to FI_BASE_URL only, and a
 * redirect stops the run instead of carrying them (or a body) elsewhere. */
export const PY_API = Object.freeze([
  "def api(method, url, *, check_redirect=True, keep_error_status=False, **kw):",
  '    """A call to FI_BASE_URL with the keys; a redirect is refused, not followed."""',
  "    try:",
  "        path = urllib.parse.urlsplit(url).path",
  "    except ValueError:",
  '        sys.exit(f"{method}: invalid request URL")',
  '    call = f"{method} {path}"',
  '    send = requests.post if method == "POST" else requests.get',
  "    received = None",
  "",
  "    def remember_response(response, **_):",
  "        nonlocal received",
  "        received = response  # Requests reads the body after the response hook",
  "",
  "    try:",
  "        resp = send(",
  "            url, headers=HEADERS, timeout=60, allow_redirects=False,",
  '            hooks={"response": remember_response}, **kw,',
  "        )",
  "    except requests.exceptions.InvalidJSONError:",
  '        sys.exit(f"{call}: Out of range float values are not JSON compliant")',
  "    except requests.exceptions.RequestException as err:",
  "        if received is None:",
  '            sys.exit(f"{call}: no readable reply")',
  "        status = received.status_code",
  "        received.close()",
  "        decode_error = isinstance(err, requests.exceptions.ContentDecodingError)",
  "        if check_redirect and 300 <= status < 400:",
  "            resp = received  # the redirect diagnostic only needs the headers",
  "        elif (keep_error_status and not 200 <= status < 300) or (",
  "            not check_redirect and (status != 200 or decode_error)",
  "        ):",
  "            resp = requests.Response()  # no JSON body; let the caller refuse it",
  "            resp.status_code = status",
  "        elif not 200 <= status < 300:",
  '            sys.exit(f"{call}: HTTP {status}")',
  "        else:",
  '            sys.exit(f"{call}: no readable reply")',
  "    if check_redirect and 300 <= resp.status_code < 400:",
  '        to = resp.headers.get("Location") or ""',
  "        try:",
  "            parts = urllib.parse.urlsplit(urllib.parse.urljoin(url, to))",
  '            host = parts.netloc.rpartition("@")[2]  # no user:password@',
  '            where = f"{parts.scheme}://{host}"',
  "        except ValueError:",
  '            where = "another address"',
  "        sys.exit(",
  '            f"FI_BASE_URL answered {resp.status_code} with a redirect to {where}; "',
  '            "set FI_BASE_URL to the address it points to"',
  "        )",
  "    return resp",
]);

// Both Python runners fail only the try that would upload a non-finite output.
export const PY_FINITE_VALUES = Object.freeze([
  "def contains_non_finite(value):",
  '    """Check numbers before stringifying, coercing or cutting a value short."""',
  "    todo, seen = [value], {}",
  "    while todo:",
  "        value = todo.pop()",
  "        if isinstance(value, float) and not math.isfinite(value):",
  "            return True",
  "        if isinstance(value, Decimal) and not value.is_finite():",
  "            return True",
  "        if not isinstance(value, (dict, list, tuple, set, frozenset, array)):",
  "            continue",
  "        if id(value) in seen:",
  "            continue",
  "        seen[id(value)] = value",
  "        if isinstance(value, dict):  # use the pairs JSON serializes",
  "            for key, item in value.items():",
  "                todo.extend((key, item))",
  "        else:",
  "            todo.extend(value)",
  "    return False",
  "",
  "",
  "def validate_try_output(result):",
  '    """Reject non-finite values and normalize the reported cost per try."""',
  '    cost, bad_cost = result.get("cost_usd"), False',
  "    if cost is not None:",
  "        try:",
  "            cost = math.nan if contains_non_finite(cost) else float(cost)",
  "        except (TypeError, ValueError, OverflowError):",
  '            result["error"] = result["error"] or "cost_usd is not a number"',
  "            cost = None",
  "        bad_cost = cost is not None and not math.isfinite(cost)",
  '        result["cost_usd"] = None if bad_cost else cost',
  "    if bad_cost or any(",
  '        contains_non_finite(result.get(key)) for key in ("output", "end_state")',
  "    ):",
  '        result.update(output=None, error="output contains a non-finite number")',
  '        if "end_state" in result:',
  '            result["end_state"] = None',
]);

// Both Python runners read the same dataset table and refuse the same conflicts.
export const PY_TABLE_READER = Object.freeze([
  "def dataset_integer(token):",
  "    # Keep exact integer cells without changing Python's process-wide limit.",
  "    try:",
  "        return int(token)",
  "    except ValueError:",
  "        return int(decimal.Decimal(token))",
  "",
  "",
  "def fetch_rows(live_inputs=None):",
  '    """This dataset\'s rows as {"id": row id, <column name>: value}."""',
  '    url = f"{FI_BASE_URL}/model-hub/develops/{DATASET_ID}/get-dataset-table/"',
  "    if live_inputs is None:",
  "        live_inputs = {}",
  "    live_inputs.clear()",
  "    page, total_pages = 0, 1",
  "    first_columns = None",
  "    while page < total_pages:",
  '        params = {"page_size": 100, "current_page_index": page}',
  '        resp = api("GET", url, params=params)',
  "        resp.raise_for_status()",
  '        result = resp.json(parse_int=dataset_integer)["result"]',
  '        columns = result.get("column_config")',
  "        if not isinstance(columns, list):",
  '            sys.exit("The dataset table did not return column_config.")',
  "        listed = []  # one entry per column; an identical repeat is skipped",
  "        for column in columns:",
  '            entry = [column["id"], column["name"]]',
  "            if entry not in listed:",
  "                listed.append(entry)",
  "        if first_columns is not None and listed != first_columns:",
  '            sys.exit("Dataset columns changed while reading pages; try again.")',
  "        names, seen = {}, set()",
  "        for column in columns:",
  '            col_id, name = column["id"], column["name"]',
  '            if name == "id":',
  "                sys.exit(",
  "                    'This dataset has a column named \"id\", which the runner '",
  '                    "uses for the row id; rename the column and run again."',
  "                )",
  "            if col_id in names:",
  "                if names[col_id] == name:",
  "                    continue",
  "                sys.exit(",
  '                    "This dataset has one column id with two different names; "',
  '                    "fix the column and run again."',
  "                )",
  "            if name in seen:",
  "                shown = json.dumps(name, ensure_ascii=False)",
  "                sys.exit(",
  '                    f"This dataset has two columns named {shown}; "',
  '                    "rename one and run again."',
  "                )",
  "            seen.add(name)",
  "            names[col_id] = name",
  "        if first_columns is None:",
  "            first_columns = listed",
  '        for row in result["table"]:',
  '            row_id = str(row["row_id"])',
  "            # Offset pages can overlap if the table changes mid-read.",
  "            if row_id in live_inputs:",
  '                sys.exit("Dataset rows changed while reading pages "',
  '                         f"(repeated row {row_id}); try again.")',
  "            values = {",
  '                col_id: (row[col_id] or {}).get("cell_value")',
  "                for col_id in names if col_id in row",
  "            }",
  "            # Native snapshots store only cells that exist.",
  "            live_inputs[row_id] = (names, values)",
  "            item = {name: values.get(col_id) for col_id, name in names.items()}",
  '            item["id"] = row_id',
  "            yield item",
  '        total_pages = result["metadata"]["total_pages"]',
  "        page += 1",
]);

/** Shared version and run-item page validation, plus the run history reader. */
export const PY_READ_RUN_ITEMS = Object.freeze([
  "def canonical_uuid(value):",
  "    if not isinstance(value, str) or len(value) != 36:",
  '        return ""',
  "    try:",
  "        canonical = str(uuid.UUID(value))",
  "    except ValueError:",
  '        return ""',
  '    return canonical if value.lower() == canonical else ""',
  "",
  "",
  "def run_label(run_uuid):",
  '    return f"run {run_uuid}" if canonical_uuid(run_uuid) else "the requested run"',
  "",
  "",
  "def run_unavailable(run_uuid):",
  "    sys.exit(",
  '        f"{run_label(run_uuid)} was not found for these keys, or the dataset "',
  '        "version it ran on was deleted: check --run, or pass --rows all "',
  '        "for a new run"',
  "    )",
  "",
  "",
  'RUN_ITEM_STATUSES = ("pending", "running", "completed", "failed", "skipped")',
  "",
  "",
  "def read_items_page(resp, path, *, run_uuid=None, version_id=None):",
  '    """Validate an entire version or history page before using its items."""',
  "    def invalid(expected):",
  '        sys.exit(f"GET {path}: invalid response (expected {expected})")',
  "",
  "    try:",
  '        text = resp.content.decode("utf-8")',
  "        body = json.loads(",
  "            text, parse_constant=reject_json_constant, parse_int=dataset_integer",
  "        )",
  "    except (ValueError, RecursionError):",
  "        body = None",
  '    page = body.get("result") if isinstance(body, dict) else None',
  "    if not isinstance(page, dict):",
  '        invalid("a result object")',
  '    items, more = page.get("items"), page.get("has_more")',
  "    if not isinstance(items, list) or not isinstance(more, bool):",
  '        invalid("result.items array and result.has_more boolean")',
  "    if run_uuid is not None:",
  '        actual = page.get("run_id")',
  "        if not isinstance(actual, str) or actual.lower() != run_uuid.lower():",
  '            invalid("result.run_id matching the requested run")',
  "    else:",
  '        version = page.get("version")',
  '        actual = version.get("id") if isinstance(version, dict) else None',
  "        answer_id = canonical_uuid(actual)",
  "        if not answer_id or answer_id != canonical_uuid(version_id):",
  '            invalid("result.version.id matching the requested version")',
  "    for item in items:",
  '        if not isinstance(item, dict) or not isinstance(item.get("example_id"), str):',
  '            invalid("string result.items[].example_id")',
  '        if not canonical_uuid(item["example_id"]):',
  '            invalid("UUID result.items[].example_id")',
  "        if run_uuid is not None:",
  '            trial = item.get("trial_number")',
  "            if type(trial) is not int:",
  '                invalid("integer result.items[].trial_number")',
  "            if not 1 <= trial <= 2147483647:",
  '                invalid("result.items[].trial_number in 1..2147483647")',
  '            if item.get("status") not in RUN_ITEM_STATUSES:',
  '                invalid("known result.items[].status")',
  "    return page",
  "",
  "",
  "def read_items(run_uuid):",
  '    """The items the run holds, from every page of its items read."""',
  '    path = f"/model-hub/experiment-runs/{run_uuid}/items/"',
  '    url = f"{FI_BASE_URL}{path}"',
  "    items, offset = [], 0",
  "    while True:",
  '        params = {"limit": 500, "offset": offset, "max_value_bytes": 0}',
  '        resp = api("GET", url, params=params, keep_error_status=True)',
  "        if resp.status_code == 404:",
  "            run_unavailable(run_uuid)",
  "        if not 200 <= resp.status_code < 300:",
  '            detail = " ".join(resp.text.split())',
  '            sys.exit(f"GET {path}: {resp.status_code} {detail}".rstrip())',
  "        page = read_items_page(resp, path, run_uuid=run_uuid)",
  '        items += page["items"]',
  '        if not page["has_more"]:',
  "            return items",
  "        offset += 500",
]);

function defaults(ids = {}) {
  return {
    datasetId: ids.datasetId ?? "",
    datasetName: ids.datasetName || "this dataset",
    experimentId: ids.experimentId ?? "",
    runId: ids.runId ?? "",
    runLabel: ids.runLabel || "#1A",
    inputColumn: ids.inputColumn || "input",
    tries: Math.max(1, Number(ids.tries) || 1),
    agentName: agentSlug(ids.agentName || "support_agent"),
    collectorUrl: collectorBase(ids.collectorUrl),
  };
}

/**
 * The install's trace collector base URL (FI_COLLECTOR_PUBLIC_URL, OTLP/HTTP:
 * http://localhost:4318 on Standalone), baked in as the FI_TRACES_URL default
 * when it is known. The Python SDK posts spans to <base>/tracer/v1/traces,
 * which the collector serves and the API at FI_BASE_URL does not. Only a
 * plain http(s) origin is kept: a placeholder or anything odd bakes in nothing.
 */
function collectorBase(url) {
  const text = String(url ?? "").trim();
  if (!/^https?:\/\/[A-Za-z0-9.\-[\]:]+\/?$/.test(text)) return "";
  return text.replace(/\/$/, "");
}

/**
 * run_and_upload.py for one framework (D23, S3): 1 fetch_rows and their
 * example ids (version resolve / items, a snapshot when a row is missing) ·
 * 2 --rows · 3 load_agent and its optional SCORES · 4 the traced loop (N at a
 * time, timeout, cost cap) · 5 the registered external-run protocol: POST
 * experiment-runs/ creates the run, results/ takes its items, record/ lists
 * it. Takes every S3 flag (RUNNER_FLAGS); Python lines ≤ 88 characters.
 * @param {{entry: object, ids: object}} p
 * @returns {string}
 */
export function traceUploadScript({ entry, ids }) {
  const d = defaults(ids);
  const a = entry?.agent ?? {
    spec: "agent.py:target",
    var: "target",
    call: "target(row)",
    output: "out",
  };
  const ins = instrumentOf(entry);
  const v = a.var || "target";
  const call = callWithParams(entry, a, v, "PARAMS", "cfg");
  const projectName = `${d.datasetName} · runs`;
  const extraImports = [...new Set([...(a.imports ?? []), ...ins.imports])]
    .filter(
      (l) =>
        !PY_STD_IMPORTS.includes(l) &&
        !/^import (argparse|concurrent|contextvars|json|os|sys|threading|time|importlib)/.test(
          l,
        ),
    )
    .sort();
  const stdImports = extraImports.filter((l) => l.startsWith("import "));
  const pkgImports = extraImports.filter((l) => l.startsWith("from "));
  const sb = ids?.sandbox ?? null;
  const cmd = (rest) => runnerCommand({ entry: a.spec, ...rest });
  const L = [];
  L.push(
    ...commentLines(
      `Uploads results as a new run of this dataset: ${UPLOAD_ROUTES}`,
    ),
  );
  L.push(
    "# Set FI_TRACES_URL to the trace collector's base URL to export spans.",
  );
  L.push(
    ...commentLines(
      `${PY_FILE} · run "${d.runLabel}" (${entry?.name ?? "your code"}) on "${d.datasetName}"`,
    ),
  );
  L.push(`#   ${cmd({ limit: 1 })}`);
  if (sb) {
    L.push(`#   ${cmd({ dryRun: true, mockTools: true, limit: 1 })}`);
    L.push(`#   ${cmd({ dryRun: true, noSandbox: true, limit: 1 })}`);
  } else L.push(`#   ${cmd({ dryRun: true, limit: 1 })}`);
  L.push(`#   ${cmd({ rows: "failed", trials: 3 })}`);
  L.push(`#   python ${PY_FILE} --config experiment.yml`);
  L.push(
    ...commentLines(
      `${sb ? "--mock-tools answers the suite's tools from each task's start_state (no sandbox); --no-sandbox runs without any tool server. " : ""}--dry-run reads sample_rows.jsonl, needs no keys and prints the requests instead of sending them. --rows all|failed|new|<id or label,…> (T4, 12); failed and new read the run named by --run and run those rows as a new run · --trials N · --concurrency N · --max-cost-usd X · --timeout-s N · --param key=value · --side-effects real|stubs|dry_run · --fail-under 0.0-1.0 (exit 1 below that pass rate).`,
    ),
  );
  L.push(...[...PY_STD_IMPORTS, ...stdImports].sort());
  L.push("");
  L.push("import requests");
  L.push("from fi_instrumentation import register");
  L.push("from fi_instrumentation.fi_types import ProjectType");
  if (sb) L.push("from http.server import BaseHTTPRequestHandler, HTTPServer");
  L.push("from opentelemetry import baggage, context, trace");
  L.push(...pkgImports);
  L.push("");
  L.push(`FI_BASE_URL = os.environ.get("FI_BASE_URL", ${lit(FI_BASE_URL)})`);
  L.push(
    d.collectorUrl
      ? `TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip() or ${lit(d.collectorUrl)}`
      : 'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip()  # trace collector',
  );
  L.push(`DATASET_ID = ${lit(d.datasetId)}`);
  L.push(`EXPERIMENT_ID = ${lit(d.experimentId)}`);
  L.push(`RUN_ID = ${lit(d.runId)}  # --run`);
  L.push(`RUN_LABEL = ${lit(d.runLabel)}`);
  L.push(`PROJECT_NAME = ${lit(projectName)}`);
  L.push(`INPUT_COLUMN = ${lit(d.inputColumn)}  # from the drawer's mapping`);
  L.push(`TRIES = ${d.tries}  # tries per row (--trials)`);
  L.push("PARAMS = {}  # --param key=value: what your agent reads");
  L.push('SIDE_EFFECTS = "real"  # --side-effects real|stubs|dry_run');
  L.push(
    'SCORE_KINDS = ("pass_fail", "percentage", "numeric")  # SCORES values',
  );
  L.push(
    'DRY_RUN_VERSION = "dry-run"  # --dry-run: stands in for the version id',
  );
  L.push("EXAMPLE_IDS = {}  # row id -> example id, fixed for each try");
  L.push("LIVE_INPUTS = {}  # row id -> (column names and values by id)");
  L.push("ITEM_INPUTS = {}  # row id -> (version format, column names, input)");
  L.push("MAX_TRIES = 10000  # rows × tries one run plans at most");
  L.push("MAX_BATCH_BYTES = 1_900_000  # results body cap: 2097152 bytes");
  L.push("MAX_ITEM_BYTES = 1_048_576  # each result item");
  L.push("MAX_FIELD_BYTES = 250_000  # output / error cap: 262144 bytes each");
  L.push("MAX_EXPLANATION_CHARS = 16_384  # each score explanation");
  L.push('TRUNCATED = " … (truncated)"');
  if (sb) {
    L.push(`SANDBOX_ENV = ${lit(sb.envVar)}  # ${sb.name}`);
    L.push('SANDBOX_URL = os.environ.get(SANDBOX_ENV, "")');
    L.push("MOCK_TOOLS = False  # --mock-tools");
    L.push(`WRITE_TOOLS = ${pyList(sideEffectTools(sb.tools))}`);
  }
  L.push("HEADERS = {");
  L.push('    "X-Api-Key": os.environ.get("FI_API_KEY", ""),');
  L.push('    "X-Secret-Key": os.environ.get("FI_SECRET_KEY", ""),');
  L.push("}");
  L.push("");
  L.push("");
  L.push(...PY_API, "", "", ...PY_READ_RUN_ITEMS);
  if (a.helper?.length) {
    L.push("");
    L.push("");
    L.push(...commentLines(`Helper for ${entry.name} (${a.source}).`));
    L.push(...a.helper);
  }
  L.push("");
  L.push("");
  L.push("# 1. fetch_rows()");
  L.push(...PY_TABLE_READER, "", "");
  L.push('def read_sample_rows(path="sample_rows.jsonl"):');
  L.push(
    '    """--dry-run: rows from a local file, one JSON object per line."""',
  );
  L.push('    with open(path, encoding="utf-8") as f:');
  L.push("        return [json.loads(line) for line in f if line.strip()]");
  L.push("");
  L.push("");
  L.push(...PY_EXAMPLE_IDS);
  L.push("");
  L.push("");
  L.push("# 2. Which rows run (--rows)");
  // options-truth L2 G4 (C4): --rows takes row ids and row labels (T4, 12)
  L.push(...PY_ROWS, "", "", ...PY_SELECT_ROWS);
  if (sb) {
    L.push("");
    L.push("");
    L.push(...commentLines(`Tools in this suite run against ${sb.name}.`));
    L.push("def start_task(row):");
    L.push(
      '    """Reset the sandbox to this task\'s start_state; returns its session."""',
    );
    L.push("    if not SANDBOX_URL:  # --no-sandbox");
    L.push("        return None");
    L.push("    if MOCK_TOOLS:");
    L.push('        MockTools.state = dict(row.get("start_state") or {})');
    L.push("        return None");
    L.push(
      '    body = {"start_state": row.get("start_state"), "side_effects": SIDE_EFFECTS}',
    );
    L.push(
      '    resp = requests.post(f"{SANDBOX_URL}/reset", json=body, timeout=60)',
    );
    L.push("    resp.raise_for_status()");
    L.push('    return resp.json()["session_id"]');
    L.push("");
    L.push("");
    L.push("def end_state(session):");
    L.push(
      '    """What the end-state checks read after your agent finishes."""',
    );
    L.push("    if not SANDBOX_URL or MOCK_TOOLS:");
    L.push("        return None  # no sandbox: end-state checks are skipped");
    L.push('    params = {"session_id": session}');
    L.push(
      '    resp = requests.get(f"{SANDBOX_URL}/state", params=params, timeout=60)',
    );
    L.push("    resp.raise_for_status()");
    L.push("    return resp.json()");
    L.push("");
    L.push("");
    L.push("class MockTools(BaseHTTPRequestHandler):");
    L.push(
      '    """--mock-tools: the suite\'s tools answer from the task\'s start_state."""',
    );
    L.push("    state = {}");
    L.push("");
    L.push("    def do_GET(self):  # /health");
    L.push('        self.answer({"ok": True, "tools": len(TOOL_NAMES)})');
    L.push("");
    L.push("    def do_POST(self):");
    L.push('        size = int(self.headers.get("Content-Length") or 0)');
    L.push('        args = json.loads(self.rfile.read(size) or b"{}")');
    L.push('        tool = self.path.rsplit("/", 1)[-1]');
    L.push('        verb, _, noun = tool.partition("_")');
    L.push('        rows = self.state.get(f"{noun}s", [])');
    L.push('        hit = [r for r in rows if r.get("id") in args.values()]');
    L.push("        if tool not in TOOL_NAMES:");
    L.push('            answer = {"error": f"unknown tool {tool}"}');
    L.push('        elif verb == "lookup" or verb == "search":');
    L.push('            answer = hit[0] if hit else {"found": False}');
    L.push('        elif tool in WRITE_TOOLS and SIDE_EFFECTS != "real":');
    L.push(
      '            answer = {"ok": True, SIDE_EFFECTS: True, "tool": tool}',
    );
    L.push("        else:");
    L.push(
      '            self.state.setdefault("calls", []).append([tool, args])',
    );
    L.push('            answer = {"ok": True, "tool": tool}');
    L.push("        self.answer(answer)");
    L.push("");
    L.push("    def answer(self, body):");
    L.push("        self.send_response(200)");
    L.push('        self.send_header("Content-Type", "application/json")');
    L.push("        self.end_headers()");
    L.push("        self.wfile.write(json.dumps(body).encode())");
    L.push("");
    L.push("    def log_message(self, *args):");
    L.push("        pass");
    L.push("");
    L.push("");
    L.push(`TOOL_NAMES = ${pyList(sb.tools ?? [])}`); // the 12 tools
    L.push("");
    L.push("");
    L.push("def start_mock_tools():");
    L.push('    server = HTTPServer(("127.0.0.1", 0), MockTools)');
    L.push(
      "    threading.Thread(target=server.serve_forever, daemon=True).start()",
    );
    L.push('    return f"http://127.0.0.1:{server.server_port}"');
  }
  L.push("");
  L.push("");
  L.push("# 3. Your agent");
  L.push("def load_agent(spec):");
  L.push(
    '    """Import `file.py:variable`: the only thing you change (--agent)."""',
  );
  L.push('    path, _, name = spec.partition(":")');
  L.push("    sys.path.insert(0, os.path.dirname(os.path.abspath(path)))");
  L.push(
    '    module_spec = importlib.util.spec_from_file_location("user_agent", path)',
  );
  L.push("    module = importlib.util.module_from_spec(module_spec)");
  L.push("    module_spec.loader.exec_module(module)");
  L.push('    if isinstance(getattr(module, "PARAMS", None), dict):');
  L.push("        module.PARAMS.update(PARAMS)  # --param reaches your module");
  L.push("    return getattr(module, name), module");
  L.push("");
  L.push("");
  L.push(
    ...commentLines(
      'Scores (optional, in the same file as your agent): SCORES = {"exact_match": "pass_fail"} (or "percentage" / "numeric") and score(row, output) returning {"exact_match": True}. Each try uploads with its scores, one metric per name.',
    ),
  );
  L.push(...PY_SCORES);
  L.push("");
  L.push("");
  L.push("def with_timeout(fn, timeout_s):");
  L.push(
    '    """Run fn in this context; a try that runs past --timeout-s is timed out."""',
  );
  L.push("    if not timeout_s:");
  L.push("        return fn()");
  L.push("    box, ctx = {}, contextvars.copy_context()");
  L.push("");
  L.push("    def work():");
  L.push("        try:");
  L.push('            box["out"] = fn()');
  L.push("        except Exception as exc:  # re-raised below");
  L.push('            box["exc"] = exc');
  L.push("");
  L.push(
    "    worker = threading.Thread(target=ctx.run, args=(work,), daemon=True)",
  );
  L.push("    worker.start()");
  L.push("    worker.join(timeout_s)");
  L.push("    if worker.is_alive():");
  L.push('        raise TimeoutError(f"no answer in {timeout_s:g} s")');
  L.push('    if "exc" in box:');
  L.push('        raise box["exc"]');
  L.push('    return box["out"]');
  L.push("");
  L.push("");
  L.push("# 4. The traced loop");
  L.push(...PY_FINITE_VALUES, "", "");
  // options-truth L2 G4 (C2): a framework that answers with a message
  // object (Haystack's ChatMessage) uploads its text, not a JSON error.
  L.push("def answer_of(value):");
  L.push(
    '    """Your agent\'s answer as JSON: a message object becomes its text."""',
  );
  L.push(
    "    if value is None or isinstance(value, (str, int, float, bool, list, dict)):",
  );
  L.push("        return value");
  L.push("    # Do not hide a non-finite number in a container's string form.");
  L.push("    if contains_non_finite(value):");
  L.push("        return value");
  L.push(
    '    return getattr(value, "text", None) or getattr(value, "content", None) or str(value)',
  );
  L.push("");
  L.push("");
  if (isOtelPreview(entry)) L.push(...commentLines(OTEL_NOTE));
  L.push(...checkLines(entry));
  L.push(
    `def run_one(${v}, row, row_id, example_id, trial, tracer, timeout_s):`,
  );
  L.push(
    '    """One try in one span with the baton fi.run_id / fi.row_id / fi.trial."""',
  );
  L.push('    text = str(row.get(INPUT_COLUMN) or "")');
  if (sb) L.push("    session = start_task(row)  # the task's start_state");
  L.push('    ctx = baggage.set_baggage("fi.run_id", RUN_ID)');
  L.push('    ctx = baggage.set_baggage("fi.row_id", row_id, context=ctx)');
  L.push('    ctx = baggage.set_baggage("fi.trial", str(trial), context=ctx)');
  L.push("    token = context.attach(ctx)");
  L.push(
    '    attrs = {"fi.run_id": RUN_ID, "fi.row_id": row_id, "fi.trial": trial}',
  );
  L.push("    attrs.update({  # what the run's trace list joins on");
  L.push('        "fi.experiment.run_id": RUN_ID,');
  L.push('        "fi.experiment.example_id": example_id,');
  L.push('        "fi.experiment.trial": trial,');
  L.push("    })");
  if (isManual(entry))
    L.push(
      '    attrs["graph.node.id"] = "target"  # set graph.node.* per step',
    );
  if (call.passesParams)
    L.push(
      '    cfg = {"configurable": PARAMS}  # --param, as the graph config',
    );
  L.push("");
  L.push("    def call():");
  L.push(`        return ${call.code}`);
  L.push("");
  L.push("    started, cost = time.time(), None");
  L.push("    row_span = (");
  L.push('        tracer.start_as_current_span("row", attributes=attrs)');
  L.push("        if tracer is not None else contextlib.nullcontext()");
  L.push("    )");
  L.push("    with row_span as span:");
  L.push(
    "        span_trace_id = span.get_span_context().trace_id if span else 0",
  );
  L.push(
    '        trace_id = format(span_trace_id, "032x") if span_trace_id else None',
  );
  L.push("        try:");
  L.push("            out = with_timeout(call, timeout_s)");
  L.push(`            output, error = answer_of(${a.output}), None`);
  L.push("            cost = cost_of(out)");
  L.push(
    "        except Exception as exc:  # recorded per row; the run goes on",
  );
  L.push('            output, error = None, f"{type(exc).__name__}: {exc}"');
  L.push("    context.detach(token)");
  L.push("    result = {");
  L.push('        "row_id": row_id,');
  L.push('        "example_id": example_id,');
  L.push('        "trial": trial,');
  L.push('        "output": output,');
  L.push('        "error": error,');
  L.push('        "latency_ms": int((time.time() - started) * 1000),');
  L.push('        "trace_id": trace_id,');
  L.push('        "cost_usd": cost,');
  L.push("    }");
  if (sb) L.push('    result["end_state"] = end_state(session)');
  L.push("    validate_try_output(result)");
  L.push(
    `    print(f"{row_id} try {trial}: {'error' if result['error'] else 'ok'}")`,
  );
  L.push("    return result");
  L.push("");
  L.push("");
  L.push("def cost_of(out):");
  L.push(
    '    """The USD a try reports (`cost_usd` in its output), for --max-cost-usd."""',
  );
  L.push("    if isinstance(out, dict):");
  L.push('        return out.get("cost_usd")');
  L.push('    return getattr(out, "cost_usd", None)');
  L.push("");
  L.push("");
  L.push(
    `def run_rows(${v}, rows, tracer, trials=TRIES, concurrency=1, timeout_s=None,`,
  );
  L.push("             max_cost_usd=None, scorer=None):");
  L.push(
    '    """Every row × try, N at a time; stops starting tries at the cost cap."""',
  );
  L.push("    spent, lock = [0.0], threading.Lock()");
  L.push("");
  L.push("    def job(row, row_id, example_id, trial):");
  L.push("        with lock:");
  L.push("            capped = max_cost_usd and spent[0] >= max_cost_usd");
  L.push("        if capped:");
  L.push('            error = f"stopped: cost cap ${max_cost_usd:g} reached"');
  L.push(
    '            return {"row_id": row_id, "example_id": example_id, "trial": trial,',
  );
  L.push(
    '                    "output": None, "error": error, "status": "stopped"}',
  );
  L.push(
    "        # Neither user function gets the pristine row or shares a copy.",
  );
  L.push("        result = run_one(");
  L.push(
    `            ${v}, copy.deepcopy(row), row_id, example_id, trial, tracer, timeout_s,`,
  );
  L.push("        )");
  L.push('        if scorer and not result["error"]:');
  L.push("            score_row(scorer, copy.deepcopy(row), result)");
  L.push("        with lock:");
  L.push('            spent[0] += result["cost_usd"] or 0.0');
  L.push("        return result");
  L.push("");
  L.push("    jobs = [");
  L.push('        (row, row["id"], EXAMPLE_IDS[str(row["id"])], trial)');
  L.push("        for row in rows for trial in range(1, trials + 1)");
  L.push("    ]");
  L.push(
    "    with concurrent.futures.ThreadPoolExecutor(max(1, concurrency)) as pool:",
  );
  L.push("        results = list(pool.map(lambda j: job(*j), jobs))");
  L.push(
    '    print(f"{len(results)} tries · {concurrency} at a time · ${spent[0]:.4f}")',
  );
  L.push("    return results");
  L.push("");
  L.push("");
  L.push("# 5. upload(results)");
  L.push(...PY_CREATE_RUN);
  L.push("");
  L.push("");
  L.push("def item_of(result, pinned):");
  L.push(
    '    """One try as the results route reads it: its example id, not its row id."""',
  );
  L.push("    # A scorer may have mutated the output before packing.");
  L.push("    validate_try_output(result)");
  L.push('    example_id, trial = result["example_id"], result["trial"]');
  L.push(
    '    stopped, error = result.get("status") == "stopped", result["error"]',
  );
  L.push(
    '    status = "skipped" if stopped else "failed" if error else "completed"',
  );
  if (sb)
    L.push(
      '    output = {"answer": result["output"], "end_state": result.get("end_state")}',
    );
  else L.push('    output = result["output"]');
  L.push('    error = error if status != "completed" else None');
  L.push(
    "    (output, cut), (error, cut_error) = bounded(output), bounded(error)",
  );
  L.push("    item = {");
  L.push('        "example_id": example_id,');
  L.push('        "trial_number": trial,');
  L.push('        "receipt_key": f"{example_id}:{trial}",');
  L.push('        "status": status,');
  L.push('        "output": output,');
  L.push('        "error": error,');
  L.push('        "trace_id": result.get("trace_id"),');
  L.push('        "latency_ms": result.get("latency_ms"),');
  L.push('        "cost": result.get("cost_usd") or None,');
  L.push('        "score_refs": score_refs(result, pinned),');
  L.push("    }");
  L.push("    limit = MAX_ITEM_BYTES if bound_item(item) else MAX_FIELD_BYTES");
  L.push(
    '    assert json_size(item) <= MAX_ITEM_BYTES, "result item exceeds byte cap"',
  );
  L.push("    assert all(");
  L.push('        len(ref.get("explanation", "")) <= MAX_EXPLANATION_CHARS');
  L.push('        for ref in item["score_refs"]');
  L.push('    ), "score explanation exceeds character cap"');
  L.push("    if limit == MAX_ITEM_BYTES or cut or cut_error:");
  L.push(
    "        print(f\"{result['row_id']} try {trial}: over {limit} bytes of JSON, \"",
  );
  L.push('              "uploaded cut short")');
  L.push("    return item");
  L.push("");
  L.push("");
  L.push(...PY_UPLOAD);
  L.push("");
  L.push("");
  L.push("def pass_rate(results):");
  L.push(
    '    """Share of tries that finished without an error and did not fail a check."""',
  );
  L.push("    ok = [");
  L.push("        r for r in results");
  L.push('        if not r.get("error") and not r.get("score_error")');
  L.push('        and r.get("passed") is not False');
  L.push("    ]");
  L.push("    return len(ok) / len(results) if results else 0.0");
  L.push("");
  L.push("");
  L.push(...PY_READ_CONFIG);
  L.push("");
  L.push("");
  L.push("def parse_args(argv=None):");
  L.push(
    `    parser = argparse.ArgumentParser(description=${lit(`Run "${d.runLabel}" and upload it.`)})`,
  );
  L.push(
    `    parser.add_argument("--agent", default=None, help=${lit(a.spec)})`,
  );
  L.push('    parser.add_argument("--run", default=None, help="the run id")');
  L.push("    parser.add_argument(");
  L.push('        "--rows", nargs="?", const="", type=parse_rows,');
  L.push('        help="all|failed|new|id-or-label,…",');
  L.push("    )");
  L.push('    parser.add_argument("--limit", type=int, default=None)');
  L.push('    parser.add_argument("--trials", type=int, default=None)');
  L.push('    parser.add_argument("--concurrency", type=int, default=None)');
  L.push('    parser.add_argument("--max-cost-usd", type=float, default=None)');
  L.push('    parser.add_argument("--timeout-s", type=float, default=None)');
  L.push(
    '    parser.add_argument("--param", action="append", default=[], help="key=value")',
  );
  L.push(
    '    parser.add_argument("--config", default=None, help="experiment.yml")',
  );
  L.push("    parser.add_argument(");
  L.push(
    '        "--side-effects", choices=["real", "stubs", "dry_run"], default=None',
  );
  L.push("    )");
  L.push('    parser.add_argument("--dry-run", action="store_true")');
  L.push('    parser.add_argument("--mock-tools", action="store_true")');
  L.push('    parser.add_argument("--no-sandbox", action="store_true")');
  L.push('    parser.add_argument("--fail-under", type=float, default=None)');
  L.push("    args = parser.parse_args(argv)");
  L.push("    cfg = read_config(args.config) if args.config else {}");
  L.push(
    '    limits, safety = cfg.get("limits") or {}, cfg.get("safety") or {}',
  );
  L.push("");
  L.push(
    "    def pick(*vals):  # the flag, then experiment.yml, then the default",
  );
  L.push('        return next((x for x in vals if x not in (None, "")), None)');
  L.push("");
  L.push(`    args.agent = pick(args.agent, cfg.get("agent"), ${lit(a.spec)})`);
  L.push('    args.run = pick(args.run, cfg.get("run_id"), RUN_ID)');
  L.push('    args.rows = parse_rows(pick(args.rows, cfg.get("rows"), "all"))');
  L.push('    args.limit = pick(args.limit, cfg.get("limit"))');
  L.push('    args.trials = int(pick(args.trials, cfg.get("trials"), TRIES))');
  L.push(
    '    args.concurrency = int(pick(args.concurrency, limits.get("concurrency"), 1))',
  );
  L.push(
    '    args.max_cost_usd = pick(args.max_cost_usd, limits.get("max_cost_usd"))',
  );
  L.push('    args.timeout_s = pick(args.timeout_s, limits.get("timeout_s"))');
  L.push(
    '    args.side_effects = pick(args.side_effects, safety.get("side_effects"), "real")',
  );
  L.push('    args.fail_under = pick(args.fail_under, cfg.get("fail_under"))');
  L.push('    params = dict(cfg.get("params") or {})');
  L.push("    for pair in args.param:");
  L.push('        key, _, value = pair.partition("=")');
  L.push("        params[key] = scalar(value)");
  L.push("    args.params = params");
  L.push("    return args");
  L.push("");
  L.push("");
  L.push("def main(argv=None):");
  L.push(
    `    global RUN_ID, PARAMS, SIDE_EFFECTS${sb ? ", MOCK_TOOLS, SANDBOX_URL" : ""}`,
  );
  L.push("    args = parse_args(argv)");
  L.push(
    "    RUN_ID, PARAMS, SIDE_EFFECTS = args.run, args.params, args.side_effects",
  );
  L.push('    os.environ["FI_PARAMS"] = json.dumps(PARAMS)');
  L.push('    os.environ["FI_SIDE_EFFECTS"] = SIDE_EFFECTS');
  if (sb) {
    L.push("    if args.no_sandbox:  # no tool server: tools answer nothing");
    L.push('        SANDBOX_URL = ""');
    L.push("    elif args.mock_tools or (args.dry_run and not SANDBOX_URL):");
    L.push("        MOCK_TOOLS, SANDBOX_URL = True, start_mock_tools()");
    L.push("    os.environ[SANDBOX_ENV] = SANDBOX_URL  # your tools read it");
  }
  L.push(
    '    if not args.dry_run and not (HEADERS["X-Api-Key"] and HEADERS["X-Secret-Key"]):',
  );
  L.push(
    '        sys.exit("Set FI_API_KEY and FI_SECRET_KEY in this shell first.")',
  );
  if (sb) {
    L.push(
      "    if not args.dry_run and not SANDBOX_URL and not args.no_sandbox:",
    );
    L.push(
      '        sys.exit(f"Set {SANDBOX_ENV}, or pass --mock-tools or --no-sandbox.")',
    );
  }
  L.push(
    "    # Validate live columns and explicit row numbers before setup or writes.",
  );
  L.push(
    "    rows = read_sample_rows() if args.dry_run else list(fetch_rows(LIVE_INPUTS))",
  );
  L.push(
    "    named = select_named_rows(rows, args.rows) if is_row_list(args.rows) else None",
  );
  L.push("    trace_provider = None");
  L.push("    traces_url = TRACES_URL");
  L.push("    if args.dry_run:  # nothing leaves this machine: no traces");
  L.push("        tracer = trace.NoOpTracer()");
  L.push("    elif not traces_url:");
  L.push("        tracer = None");
  L.push("        print(");
  L.push(
    '            "Skipping span export: to export spans, set FI_TRACES_URL to your"',
  );
  L.push(
    '            " trace collector\'s URL (http://localhost:4318 on a local install)."',
  );
  L.push("        )");
  L.push("    else:");
  L.push("        # Older SDKs read FI_BASE_URL rather than FI_TRACES_URL.");
  L.push('        upload_base = os.environ.get("FI_BASE_URL")');
  L.push('        os.environ["FI_BASE_URL"] = traces_url');
  L.push("        try:");
  L.push("            trace_provider = register(");
  L.push("                project_type=ProjectType.EXPERIMENT,");
  L.push("                project_name=PROJECT_NAME,");
  L.push("                project_version_name=RUN_LABEL,");
  L.push("                verbose=False,");
  // agent.py of a harness records its steps with the global tracer.
  if (isOtelPreview(entry) || ids?.globalTracer)
    L.push("                set_global_tracer_provider=True,");
  L.push("            )");
  L.push("        finally:");
  L.push("            if upload_base is None:");
  L.push('                os.environ.pop("FI_BASE_URL", None)');
  L.push("            else:");
  L.push('                os.environ["FI_BASE_URL"] = upload_base');
  ins.calls.forEach((c) => L.push(`        ${c}`));
  L.push('        tracer = trace_provider.get_tracer("run_and_upload")');
  L.push(`    ${v}, module = load_agent(args.agent)`);
  L.push("    scorer = scores_of(module)");
  L.push("    if args.dry_run:  # each row's id stands in for its example id");
  L.push("        version_id = DRY_RUN_VERSION");
  L.push('        found = {str(r["id"]): r["id"] for r in rows}');
  L.push('    elif args.rows in ("failed", "new") and RUN_ID:');
  L.push(
    "        version_id, found = run_version(RUN_ID)  # never the latest version",
  );
  L.push("    else:");
  L.push("        version_id = latest_version()");
  L.push("        found = version_items(version_id) if version_id else {}");
  L.push("    picked = named");
  L.push("    if picked is None:");
  L.push(
    "        picked = select_rows(rows, args.rows, found, dry_run=args.dry_run)",
  );
  L.push("    if args.limit:");
  L.push("        picked = picked[: int(args.limit)]");
  L.push("    if not picked:");
  L.push('        print(f"No rows to run (--rows {args.rows}).")');
  L.push("        return");
  L.push(
    "    if len(picked) * args.trials > MAX_TRIES:  # the create route's cap",
  );
  L.push(
    '        sys.exit(f"{len(picked)} rows × {args.trials} tries is over {MAX_TRIES} "',
  );
  L.push(
    '                 f"tries for one run: pass --limit {MAX_TRIES // args.trials} "',
  );
  L.push('                 "(or fewer --trials)")');
  L.push("    if not args.dry_run and (");
  L.push("        not version_id");
  L.push(
    '        or any(str(r["id"]) not in found or not matches_input(r) for r in picked)',
  );
  L.push("    ):");
  L.push(
    "        # Snapshot all live rows so --limit N never leaves a partial version.",
  );
  L.push("        snapshot = rows if len(rows) <= MAX_TRIES else picked");
  L.push("        version_id = save_version(snapshot, version_id)");
  L.push("        found = version_items(version_id)");
  L.push(
    '    if args.rows in ("failed", "new"):  # a finished item stays as it is',
  );
  L.push("        earlier, RUN_ID = RUN_ID, str(uuid.uuid4())");
  L.push(
    '        print(f"retrying {len(picked)} rows of run {earlier} as run {RUN_ID}")',
  );
  L.push("    RUN_ID = RUN_ID or str(uuid.uuid4())  # baggage carries it");
  L.push("    EXAMPLE_IDS.update(found)");
  L.push("    pinned = pin_scores(scorer, dry_run=args.dry_run)");
  L.push(
    "    create_run(version_id, picked, found, args.trials, pinned, args.dry_run)",
  );
  L.push("    if PARAMS:");
  L.push('        print(f"params {json.dumps(PARAMS)}")');
  L.push(`    results = run_rows(`);
  L.push(`        ${v},`);
  L.push("        picked,");
  L.push("        tracer,");
  L.push("        trials=args.trials,");
  L.push("        concurrency=args.concurrency,");
  L.push(
    "        timeout_s=float(args.timeout_s) if args.timeout_s else None,",
  );
  L.push(
    "        max_cost_usd=float(args.max_cost_usd) if args.max_cost_usd else None,",
  );
  L.push("        scorer=scorer,");
  L.push("    )");
  L.push("    if trace_provider:");
  L.push("        trace_provider.force_flush()");
  L.push("    upload(results, pinned, dry_run=args.dry_run)");
  L.push("    if EXPERIMENT_ID:");
  L.push("        record(dry_run=args.dry_run)");
  L.push("    if results and not args.dry_run:");
  L.push("        acknowledge_upload(RUN_ID)");
  L.push("    rate = pass_rate(results)");
  L.push('    print(f"pass rate {rate:.2f}")');
  L.push(
    "    if args.fail_under is not None and rate < float(args.fail_under):",
  );
  L.push(
    '        sys.exit(f"pass rate {rate:.2f} is below --fail-under {args.fail_under}")',
  );
  L.push("");
  L.push("");
  L.push(...PY_CONFIRM_UPLOAD, "", "", ...PY_ACKNOWLEDGE_UPLOAD, "", "");
  L.push('if __name__ == "__main__":');
  L.push("    main()");
  return `${L.join("\n")}\n`;
}

// Keep the code and harness runners on the same acknowledgement contract.
export const PY_CONFIRM_UPLOAD = [
  "def reject_json_constant(value):",
  '    raise ValueError(f"Not a JSON number: {value}")',
  "",
  "",
  "def upload_reply(resp):",
  "    if resp.status_code != 200:",
  '        return None, f"HTTP {resp.status_code}"',
  "    try:",
  '        text = (resp.content or b"").decode("utf-8", errors="strict")',
  "        body = json.loads(text, parse_constant=reject_json_constant)",
  "    except (ValueError, RecursionError):",
  '        return None, "the reply is not JSON"',
  '    result = body.get("result") if isinstance(body, dict) else None',
  "    if not isinstance(result, dict):",
  '        return None, "the reply is missing result"',
  "    return result, None",
  "",
  "",
  "def run_ack_error(run_uuid, acknowledged_id, field):",
  "    if not isinstance(acknowledged_id, str):",
  '        return f"the reply is missing {field}"',
  "    if acknowledged_id.lower() != run_uuid.lower():",
  '        return "the reply names another run"',
  "    return None",
  "",
  "",
  "def batch_ack_error(result, run_uuid, batch):",
  '    run = result.get("run")',
  "    if not isinstance(run, dict):",
  '        return "the reply is missing result.run"',
  '    why = run_ack_error(run_uuid, run.get("id"), "result.run.id")',
  "    if why:",
  "        return why",
  '    items = result.get("items")',
  "    if not isinstance(items, list):",
  '        return "the reply is missing result.items"',
  "    ack = set()",
  "    for item in items:",
  '        example = item.get("example_id") if isinstance(item, dict) else None',
  "        if not isinstance(example, str):",
  '            return "the reply is missing result.items[].example_id"',
  '        trial = item.get("trial_number")',
  "        if type(trial) is not int:",
  '            return "the reply is missing result.items[].trial_number"',
  "        ack.add((example.lower(), trial))",
  '    sent = {(i["example_id"].lower(), i["trial_number"]) for i in batch}',
  "    if len(items) != len(batch) or ack != sent:",
  "        count = len(items) if len(items) > len(batch) else len(ack & sent)",
  '        return f"the reply acknowledges {count} of {len(batch)} tries"',
  "    return None",
  "",
  "",
  "def confirm_batch(resp, run_uuid, batch, n, total):",
  "    if resp.status_code == 409:  # e.g. a finished try sent again",
  "        try:",
  "            body = resp.json()",
  "        except (ValueError, RecursionError):",
  "            body = None",
  '        message = body.get("message") if isinstance(body, dict) else None',
  '        reason = " ".join(message.split()) if isinstance(message, str) else ""',
  '        reason = reason or "conflict"',
  "        sys.exit(",
  '            f"run {run_uuid} did not take batch {n} of {total}: {reason}; "',
  '            "omit --run for a new run, or pass --rows failed --run "',
  '            f"{run_uuid} to retry its failed rows"',
  "        )",
  "    result, why = upload_reply(resp)",
  "    why = why or batch_ack_error(result, run_uuid, batch)",
  "    if why:",
  "        sys.exit(",
  '            f"run {run_uuid} did not acknowledge batch {n} of {total} ({why}); "',
  '            "nothing was recorded and no receipt was written"',
  "        )",
  "",
  "",
  "def confirm_record(resp, run_uuid):",
  "    result, why = upload_reply(resp)",
  "    if not why:",
  '        why = run_ack_error(run_uuid, result.get("run_id"), "result.run_id")',
  '        if not why and result.get("recorded") is not True:',
  '            why = "the reply is missing result.recorded"',
  "    if why:",
  "        sys.exit(",
  '            f"run {run_uuid} was not confirmed as recorded ({why}); "',
  '            "no receipt was written"',
  "        )",
];

export const PY_ACKNOWLEDGE_UPLOAD = [
  "def acknowledge_upload(uploaded_run_id):",
  '    path = os.environ.get("FI_UPLOADED_RUN_FILE")',
  "    if path:",
  '        with open(path, "w", encoding="utf-8") as uploaded:',
  '            uploaded.write(f"{uploaded_run_id}\\n")',
];

/**
 * The framework call with the run's params. LangGraph and
 * LangChain take the UI's params as `config={"configurable": params}`;
 * other calls stay as the catalog gives them.
 */
function callWithParams(entry, a, local, paramsVar = "params", configVar) {
  let code = String(a.call ?? "target(row)");
  if (a.var && local !== a.var)
    code = code.replace(new RegExp(`\\b${a.var}\\(`), `${local}(`);
  if (["langgraph", "langchain"].includes(entry?.id) && /\.invoke\(/.test(code))
    return {
      code: code.replace(
        /\)$/,
        configVar
          ? `, config=${configVar})`
          : `, config={"configurable": ${paramsVar}})`,
      ),
      passesParams: true,
    };
  return { code, passesParams: false };
}

/** `--config experiment.yml`: the subset of YAML experiment.yml uses (stdlib). */
export const PY_READ_CONFIG = Object.freeze([
  "def scalar(text):",
  '    """A YAML / CLI value: numbers, true/false/null, quoted or bare text."""',
  "    text = text.strip()",
  '    if text in ("", "~", "null"):',
  "        return None",
  "    try:",
  "        return json.loads(text)",
  "    except ValueError:",
  '        return text.strip("\'")',
  "",
  "",
  "def read_config(path):",
  '    """experiment.yml: `key: value`, one level of nested maps, `- item` lists."""',
  "    cfg, parent = {}, None",
  '    with open(path, encoding="utf-8") as f:',
  "        for raw in f:",
  '            line = raw.split(" #", 1)[0].rstrip()',
  '            if not line.strip() or line.lstrip().startswith("#"):',
  "                continue",
  '            nested, item = raw.startswith(" "), line.strip()',
  '            if nested and item.startswith("- ") and parent:',
  "                if not isinstance(cfg[parent], list):",
  "                    cfg[parent] = []",
  "                cfg[parent].append(scalar(item[2:]))",
  "                continue",
  '            key, _, value = item.partition(":")',
  "            if nested and parent:",
  "                if not isinstance(cfg[parent], dict):",
  "                    cfg[parent] = {}",
  "                cfg[parent][key.strip()] = scalar(value)",
  "            elif value.strip():",
  "                cfg[key.strip()], parent = scalar(value), None",
  "            else:",
  "                cfg[key.strip()], parent = {}, key.strip()",
  "    return cfg",
]);

// Match inputs saved by either snapshot format in both Python runners.
export const PY_INPUT_IDENTITY = Object.freeze([
  "def saved_input_format(result):",
  '    metadata = (result.get("version") or {}).get("metadata")',
  "    if not isinstance(metadata, dict):",
  "        return None, None",
  '    kind = metadata.get("capture", metadata.get("snapshot_format"))',
  '    if kind == "external-runner-v1":',
  '        return kind, metadata.get("column_order")',
  '    return kind, saved_column_names(metadata.get("columns"))',
  "",
  "",
  "def saved_column_names(columns):",
  "    if not isinstance(columns, list):",
  "        return None",
  "    names = {}",
  "    for column in columns:",
  "        if not isinstance(column, dict):",
  "            return None",
  '        col_id, name = column.get("id"), column.get("name")',
  "        if not isinstance(col_id, str) or not isinstance(name, str):",
  "            return None",
  "        if col_id in names:",
  "            return None",
  "        names[col_id] = name",
  "    return names",
  "",
  "",
  "def matches_saved_input(row, live_inputs, snapshot):",
  "    kind, names, stored = snapshot",
  '    if kind == "external-runner-v1":',
  '        live = {key: value for key, value in row.items() if key != "id"}',
  "        # Exact key order rules out repeats or non-string names too.",
  "        if not isinstance(names, list) or names != list(live):",
  "            return False",
  '    elif kind == "dataset-rows-v1":',
  '        live_names, values = live_inputs[str(row["id"])]',
  "        # The agent sees the column names in table order.",
  "        if names is None or list(names.items()) != list(live_names.items()):",
  "            return False",
  '        live = {"values": values}',
  "    else:",
  "        return False",
  "    # Exact keys and values: unknown shape, missing or transformed cells differ.",
  "    return json.dumps(stored, sort_keys=True) == json.dumps(live, sort_keys=True)",
]);

/** Example ids for the rows (§2): the dataset's version as of now (for
 * --rows failed | new the version the --run run ran on), its row → example
 * map, and a snapshot version when a row is not in it yet. */
const PY_EXAMPLE_IDS = Object.freeze([
  "def version_items(version_id, missing=None):",
  '    """Row id -> example id: a run plans the version\'s examples, not its rows."""',
  '    path = f"/model-hub/datasets/{DATASET_ID}/versions/{version_id}/"',
  '    url = f"{FI_BASE_URL}{path}"',
  "    found, offset = {}, 0",
  "    ITEM_INPUTS.clear()",
  "    while True:",
  '        params = {"limit": 500, "offset": offset}',
  '        resp = api("GET", url, params=params)',
  "        if resp.status_code == 404 and missing:  # the version is gone",
  "            sys.exit(missing)",
  "        resp.raise_for_status()",
  "        result = read_items_page(resp, path, version_id=version_id)",
  "        kind, names = saved_input_format(result)",
  '        for item in result["items"]:',
  '            if item.get("legacy_row"):',
  '                row_id = str(item["legacy_row"])',
  '                found[row_id] = item["example_id"]',
  '                ITEM_INPUTS[row_id] = (kind, names, item.get("input"))',
  '        if not result["has_more"]:',
  "            return found",
  "        offset += 500",
  "",
  "",
  ...PY_INPUT_IDENTITY,
  "",
  "",
  "def matches_input(row):",
  '    row_id = str(row["id"])',
  "    snapshot = ITEM_INPUTS.get(row_id, (None, None, None))",
  "    return matches_saved_input(row, LIVE_INPUTS, snapshot)",
  "",
  "",
  "def latest_version():",
  '    """The id of this dataset\'s version as of now; None before its first one."""',
  '    url = f"{FI_BASE_URL}/model-hub/datasets/{DATASET_ID}/versions/resolve/"',
  "    now = datetime.datetime.now(datetime.timezone.utc).isoformat()",
  '    resp = api("GET", url, params={"as_of": now})',
  "    if resp.status_code == 404:",
  "        return None",
  "    resp.raise_for_status()",
  '    return resp.json()["result"]["version"]["id"]',
  "",
  "",
  "def run_version(earlier_run):",
  '    """The version the run --run names ran on, and its row -> example map."""',
  "    label = run_label(earlier_run)",
  '    hint = "check --run, or pass --rows all for a new run"',
  '    url = f"{FI_BASE_URL}/model-hub/experiment-runs/{earlier_run}/"',
  '    resp = api("GET", url)',
  "    if 400 <= resp.status_code < 500:  # a deleted version 404s its runs too",
  "        run_unavailable(earlier_run)",
  "    if 500 <= resp.status_code < 600:",
  '        sys.exit(f"could not read {label} (HTTP {resp.status_code}): "',
  '                 "try again, or pass --rows all for a new run")',
  "    resp.raise_for_status()",
  "    try:",
  "        body = resp.json()",
  "    except (ValueError, RecursionError):",
  "        body = None",
  '    run = body.get("result") if isinstance(body, dict) else None',
  "    if not isinstance(run, dict):",
  '        sys.exit(f"{label} did not return valid run details: {hint}")',
  '    version_id = canonical_uuid(run.get("dataset_version_id"))',
  "    if not version_id:",
  '        sys.exit(f"{label} did not return a valid dataset version id: {hint}")',
  '    dataset_id = run.get("dataset_id")',
  "    if not isinstance(dataset_id, str) or dataset_id.lower() != DATASET_ID.lower():",
  '        sys.exit(f"{label} is a run of another dataset, not {DATASET_ID}: check --run")',
  "    gone = (",
  '        f"the dataset version {label} ran on ({version_id}) is gone, "',
  '        "so its rows cannot be matched; pass --rows all for a new run"',
  "    )",
  "    return version_id, version_items(version_id, missing=gone)",
  "",
  "",
  "def save_version(rows, parent_id):",
  '    """Save this dataset\'s rows as a snapshot version; returns its id."""',
  "    items = []",
  "    for row in rows:",
  '        values = {k: v for k, v in row.items() if k != "id"}',
  '        items.append({"input": values, "legacy_row_id": row["id"]})',
  '    body = {"items": items}',
  "    if parent_id:",
  '        body["parent_version_id"] = parent_id',
  '    body["description"] = "run_and_upload.py snapshot"',
  "    # a capture, not a saved version: never the dataset's latest version",
  '    body["metadata"] = {"capture": "external-runner-v1",',
  '                        "column_order": list(items[0]["input"])}',
  '    url = f"{FI_BASE_URL}/model-hub/datasets/{DATASET_ID}/versions/"',
  '    resp = api("POST", url, json=body)',
  "    resp.raise_for_status()",
  '    print(f"saved the {len(rows)} rows as a snapshot version of this dataset")',
  '    return resp.json()["result"]["id"]',
]);

/** The same flag value and id/label/position matching in both Python runners. */
export const PY_ROWS = Object.freeze([
  "def parse_rows(value):",
  "    # argparse passes an empty string when --rows is present without a value.",
  "    if isinstance(value, list):",
  '        value = ",".join(map(str, value))',
  "    value = str(value).strip()",
  '    if not any(entry.strip() for entry in value.split(",")):',
  "        sys.exit(",
  '            "--rows needs a value: all, failed, new, or a comma-separated "',
  '            "list of row ids or labels"',
  "        )",
  "    return value",
  "",
  "",
  "def is_row_list(which):",
  '    return which not in ("all", "failed", "new")',
  "",
  "",
  "def row_number(row, position):",
  '    value = row.get("n")',
  "    if type(value) is int and value > 0:",
  "        try:",
  "            return str(value)",
  "        except ValueError:  # The integer also exceeds the formatting limit.",
  "            return str(decimal.Decimal(value))",
  "    if isinstance(value, str) and value.isascii() and value.isdecimal():",
  '        if value[0] != "0":',
  "            return value",
  "    return str(position)",
  "",
  "",
  "def row_names(row, n):",
  '    """A row answers to its id, its label, its number (12) and T12."""',
  '    names = (row.get("id"), row.get("label"), n, f"T{n}")',
  '    return {str(x).upper() for x in names if x is not None and x != ""}',
  "",
  "",
  "def select_named_rows(rows, which):",
  '    wanted = {w.strip().upper() for w in which.split(",") if w.strip()}',
  "    numbers, selected = set(), []",
  "    for i, row in enumerate(rows, 1):",
  "        n = row_number(row, i)",
  "        if n in numbers:",
  "            sys.exit(",
  '                f"Two dataset rows have number {n}; fix or rename the column n."',
  "            )",
  "        numbers.add(n)",
  "        if row_names(row, n) & wanted:",
  "            selected.append(row)",
  "    return selected",
]);

/** Failed and new read the earlier run named by `--run` and run as a new run. */
const PY_SELECT_ROWS = Object.freeze([
  "def select_rows(rows, which, found, dry_run=False):",
  '    """--rows all | failed | new: failed and new read the --run run."""',
  '    if which == "all":',
  "        return rows",
  "    if not RUN_ID:",
  '        sys.exit(f"--rows {which} needs --run <earlier run id>")',
  "    if dry_run:",
  '        url = f"{FI_BASE_URL}/model-hub/experiment-runs/{RUN_ID}/items/"',
  '        print(f"[dry-run] GET {url}")',
  '        print(f"[dry-run] no items read: every row counts as {which}")',
  "        return rows",
  "    seen = {}",
  "    for item in read_items(RUN_ID):",
  '        seen.setdefault(str(item["example_id"]), set()).add(item["status"])',
  "",
  "    def statuses(row):",
  '        return seen.get(str(found.get(str(row["id"]))), set())',
  "",
  '    if which == "new":',
  "        return [r for r in rows if not statuses(r)]",
  '    return [r for r in rows if "failed" in statuses(r)]',
]);

/** Optional scores: SCORES + score(row, output) in the agent's module, one
 * external metric per name, pinned on the run and sent as score_refs. */
const PY_SCORES = Object.freeze([
  "def scores_of(module):",
  '    """(SCORES, score) from your module; None when it defines no SCORES."""',
  '    kinds, fn = getattr(module, "SCORES", None), getattr(module, "score", None)',
  "    if not kinds:",
  "        return None",
  "    if not callable(fn):",
  '        sys.exit("SCORES needs a score(row, output) function in the same file.")',
  "    bad = [kind for kind in kinds.values() if kind not in SCORE_KINDS]",
  "    if bad:",
  '        sys.exit(f"SCORES values are pass_fail, percentage or numeric, not {bad[0]}")',
  "    return dict(kinds), fn",
  "",
  "",
  "def pin_scores(scorer, dry_run=False):",
  '    """One external metric per score name: {name: (metric id, version id)}."""',
  "    if not scorer:",
  "        return {}",
  "    kinds, fn = scorer",
  "    try:",
  "        source = inspect.getsource(fn)",
  "    except (OSError, TypeError):",
  '        source = ""',
  '    url = f"{FI_BASE_URL}/model-hub/datasets/{DATASET_ID}/external-metrics/"',
  "    pinned = {}",
  "    for name, kind in kinds.items():",
  '        digest = hashlib.sha256(f"{name}:{kind}:{source}".encode()).hexdigest()',
  "        body = {",
  '            "name": name,',
  '            "output_type": kind,',
  '            "higher_is_better": True,',
  '            "source_hash": digest,',
  "        }",
  "        if dry_run:",
  '            print(f"[dry-run] POST {url}")',
  "            print(json.dumps(body, indent=2))",
  '            pinned[name] = (f"{DRY_RUN_VERSION}-{name}", DRY_RUN_VERSION)',
  "            continue",
  '        resp = api("POST", url, json=body)',
  "        resp.raise_for_status()",
  '        result = resp.json()["result"]',
  '        pinned[name] = (result["metric_id"], result["evaluator_version_id"])',
  "    return pinned",
  "",
  "",
  "def as_score(kind, value):",
  '    """A score as the number a score_ref carries (pass_fail: 1.0 or 0.0)."""',
  '    if kind == "pass_fail":',
  "        return 1.0 if value else 0.0",
  "    return float(value)",
  "",
  "",
  "def score_row(scorer, row, result):",
  '    """Your score(row, output) for one finished try, kept on its result."""',
  "    kinds, fn = scorer",
  "    try:",
  '        values = fn(row, result["output"]) or {}',
  "        scores = {}",
  "        for name, value in values.items():",
  "            if name not in kinds:",
  "                continue",
  "            score = (",
  "                math.nan if contains_non_finite(value)",
  "                else as_score(kinds[name], value)",
  "            )",
  "            if not math.isfinite(score):",
  '                error = f"score {name} is not a finite number"',
  "                result.update(error=error, score_error=error)",
  "                return",
  "            scores[name] = score",
  '        result["scores"] = scores',
  "    except Exception as exc:  # recorded on the try; the run goes on",
  '        result["score_error"] = f"{type(exc).__name__}: {exc}"',
  '    checks = [name for name, kind in kinds.items() if kind == "pass_fail"]',
  "    if checks:  # pass_rate and --fail-under read these checks",
  '        scores = result.get("scores") or {}',
  "        passed = all(scores[name] for name in checks if name in scores)",
  '        result["passed"] = passed and "score_error" not in result',
]);

/** The run this file creates (its plan) and the score_refs of one try. */
const PY_CREATE_RUN = Object.freeze([
  "def create_run(version_id, rows, found, trials, pinned, dry_run=False):",
  '    """POST the run: its plan is these rows × tries, as the version\'s examples."""',
  '    url = f"{FI_BASE_URL}/model-hub/experiment-runs/"',
  "    plan = [",
  '        {"example_id": found[str(r["id"])], "trial_number": t}',
  "        for r in rows",
  "        for t in range(1, trials + 1)",
  "    ]",
  "    body = {",
  '        "run_id": RUN_ID,',
  '        "dataset_version_id": version_id,',
  '        "expected_items": plan,',
  '        "experiment_id": EXPERIMENT_ID or None,',
  '        "evaluator_metric_ids": [metric_id for metric_id, _ in pinned.values()],',
  '        "model_config": {},',
  '        "metadata": {"runner": "run_and_upload.py", "label": RUN_LABEL},',
  "    }",
  "    if dry_run:",
  '        print(f"[dry-run] POST {url}")',
  "        print(json.dumps(body, indent=2))",
  "        return",
  '    resp = api("POST", url, json=body)',
  "    if resp.status_code == 404:",
  "        sys.exit(",
  '            "the dataset version or experiment was not found for these keys "',
  '            "(check FI_BASE_URL and the keys\' workspace)"',
  "        )",
  "    if resp.status_code == 409:",
  "        sys.exit(",
  '            f"Run {RUN_ID} was already used with a different plan: "',
  '            "pass a new --run (or omit it)."',
  "        )",
  "    resp.raise_for_status()",
  '    result = resp.json()["result"]',
  '    status = result.get("status") or "draft"',
  '    if status != "draft":  # a replay of a run that has results: none run again',
  "        sys.exit(",
  '            f"run {RUN_ID} already has results ({status}); omit --run for a new "',
  '            f"run, or pass --rows failed --run {RUN_ID} to retry its failed rows"',
  "        )",
  '    shown = [RUN_ID, result.get("label"), result.get("app_url")]',
  '    print("run " + " · ".join(str(x) for x in shown if x))',
  "",
  "",
  "def score_refs(result, pinned):",
  '    """The try\'s scores on the metrics the run pinned (none without SCORES)."""',
  "    refs = []",
  '    explanation = normalize_surrogates(result.get("score_error") or "")',
  "    if len(explanation) > MAX_EXPLANATION_CHARS:",
  "        keep = MAX_EXPLANATION_CHARS - len(TRUNCATED)",
  "        explanation = explanation[:keep] + TRUNCATED",
  "    for name, (metric_id, version_id) in pinned.items():",
  '        ref = {"metric_id": metric_id, "evaluator_version_id": version_id}',
  "        if explanation:",
  '            ref.update(status="error", explanation=explanation)',
  '        elif name in (result.get("scores") or {}):',
  '            ref.update(status="assessed", value=result["scores"][name])',
  "        else:",
  "            continue",
  "        refs.append(ref)",
  "    return refs",
]);

/** The results upload (batches of at most 100 items and MAX_BATCH_BYTES, the
 * route's own caps, with outputs over MAX_FIELD_BYTES cut short) and the
 * experiment's record call. */
const PY_UPLOAD = Object.freeze([
  "def json_size(value):",
  '    """Server byte count: compact JSON with non-ASCII escaped."""',
  '    return len(json.dumps(value, separators=(",", ":"), allow_nan=False))',
  "",
  "",
  "def normalize_surrogates(text):",
  "    # JSON decoding joins explicit surrogate pairs. Do that before slicing.",
  "    if text.isascii():",
  "        return text",
  '    encoded = text.encode("utf-16-le", "surrogatepass")',
  '    return encoded.decode("utf-16-le", "surrogatepass")',
  "",
  "",
  "def shorten_text(text, limit, char_limit=None):",
  "    # Count the marker in both the character limit and the JSON byte limit.",
  "    text = normalize_surrogates(text)",
  "    lo, hi = 0, min(len(text), 200_000, max(0, limit))",
  "    if char_limit is not None:",
  "        hi = min(hi, char_limit - len(TRUNCATED))",
  "    if json_size(text[:hi] + TRUNCATED) <= limit:",
  "        return text[:hi] + TRUNCATED",
  "    while lo < hi:",
  "        mid = (lo + hi + 1) // 2",
  "        if json_size(text[:mid] + TRUNCATED) <= limit:",
  "            lo = mid",
  "        else:",
  "            hi = mid - 1",
  "    return text[:lo] + TRUNCATED",
  "",
  "",
  "def bounded(value, limit=MAX_FIELD_BYTES):",
  '    """(value, False), or (its JSON text cut short, True) when over the cap."""',
  "    if json_size(value) <= limit:",
  "        return value, False",
  "    text = json.dumps(value, ensure_ascii=False, allow_nan=False)",
  "    return shorten_text(text, limit), True",
  "",
  "",
  "def bound_item(item):",
  "    size = json_size(item)",
  "    if size <= MAX_ITEM_BYTES:",
  "        return False",
  '    refs = [ref for ref in item["score_refs"] if "explanation" in ref]',
  "    if refs:",
  "        # Error refs share one explanation. Split the remaining room evenly.",
  '        text = refs[0]["explanation"]',
  "        limit = json_size(text) + (MAX_ITEM_BYTES - size) // len(refs)",
  "        cut = shorten_text(text, limit, char_limit=MAX_EXPLANATION_CHARS)",
  "        for ref in refs:",
  '            ref["explanation"] = cut',
  '    for key in ("output", "error"):',
  "        size = json_size(item)",
  "        if size <= MAX_ITEM_BYTES:",
  "            break",
  "        if item[key] is not None:",
  "            limit = json_size(item[key]) + MAX_ITEM_BYTES - size",
  "            item[key], _ = bounded(item[key], limit)",
  "    return True",
  "",
  "",
  "def batches_of(items):",
  '    """Items in order, at most 100 and MAX_BATCH_BYTES of JSON per request."""',
  '    empty = len(json.dumps({"items": []}, allow_nan=False))',
  "    batches, size = [[]], empty",
  "    for item in items:",
  "        # requests adds spaces; this also covers the raw body limit.",
  '        grows = len(json.dumps(item, allow_nan=False)) + 2  # plus ", "',
  "        full = len(batches[-1]) == 100 or size + grows > MAX_BATCH_BYTES",
  "        if batches[-1] and full:",
  "            batches.append([])",
  "            size = empty",
  "        batches[-1].append(item)",
  "        size += grows",
  "    return [batch for batch in batches if batch]",
  "",
  "",
  "def upload(results, pinned, dry_run=False):",
  '    """POST every try to the run\'s results route, in batches the route takes."""',
  '    url = f"{FI_BASE_URL}/model-hub/experiment-runs/{RUN_ID}/results/"',
  "    batches = batches_of([item_of(r, pinned) for r in results])",
  "    for n, batch in enumerate(batches, start=1):",
  '        body = {"items": batch}',
  "        if dry_run:",
  '            print(f"[dry-run] POST {url}")',
  "            print(json.dumps(body, indent=2, allow_nan=False))",
  "            continue",
  "        # Requests serializes json=body with allow_nan=False as well.",
  '        resp = api("POST", url, json=body, check_redirect=False)',
  "        confirm_batch(resp, RUN_ID, batch, n, len(batches))",
  '        print(f"uploaded batch {n} of {len(batches)}")',
  "",
  "",
  "def record(dry_run=False):",
  '    """List the run in the experiment (EXPERIMENT_ID), so its page shows it."""',
  "    url = (",
  '        f"{FI_BASE_URL}/model-hub/experiments/v2/{EXPERIMENT_ID}"',
  '        f"/runs/{RUN_ID}/record/"',
  "    )",
  "    if dry_run:",
  '        print(f"[dry-run] POST {url}")',
  '        print("{}")',
  "        return",
  '    resp = api("POST", url, json={}, check_redirect=False)',
  "    confirm_record(resp, RUN_ID)",
]);

export function keysStep(n, ids = {}) {
  const k = ids.keys ?? {};
  const api = k.apiKey || "";
  const secret = k.secretKey || "";
  const copy = `export FI_API_KEY=${api ? lit(api) : '""'}\nexport FI_SECRET_KEY=${secret ? lit(secret) : '""'}`;
  const shown = `export FI_API_KEY=${maskSecret(api) || "…"} FI_SECRET_KEY=${maskSecret(secret) || "…"}`;
  return {
    n,
    id: "keys",
    title: "Keys",
    lang: "bash",
    code: shown,
    copyText: copy,
    masked: true,
    status: "today",
    note: "FI_API_KEY and FI_SECRET_KEY in this shell",
    keysLink: "/dashboard/keys",
  };
}

/**
 * Run on your machine (IT-R1 G1 P1): three steps · 1 Install and set keys ·
 * 2 Point it at your agent · 3 Run it and watch. The complete script is
 * `file` (shown collapsed); `status` is the panel's one status line.
 * @returns {{steps: object[], fileName: string, file: string, status: "today"}}
 */
export function traceUploadSteps({ entry, ids }) {
  const a = entry?.agent ?? { spec: "agent.py:target" };
  const file = traceUploadScript({ entry, ids });
  const cmd = (o = {}) =>
    runnerCommand({ entry: a.spec, sideEffects: ids?.sideEffects, ...o });
  // options-truth L2 G4 (C1): the form's flags (ids.run, runFlagsOf) ride
  // on every command this card prints; without them the plain commands.
  const f = ids?.run ?? null;
  const form = f
    ? {
        runId: f.runId,
        trials: f.trials ?? ids?.tries,
        limits: f.limits,
        params: f.params,
      }
    : { trials: ids?.tries };
  const ns = { noSandbox: Boolean(f?.noSandbox && ids?.sandbox) };
  // the no-keys tries keep the form's tries, limits and params (no run id)
  const dry = f ? { ...form, runId: undefined } : {};
  const run = cmd({ ...form, rows: f?.rows, ...ns });
  return {
    fileName: PY_FILE,
    file,
    // The collector address baked in as the FI_TRACES_URL default, or "".
    collectorUrl: collectorBase(ids?.collectorUrl),
    // options-truth L3 G4 fix 5: the 1-row command runs the first picked
    // row (as the stand-in does): picked T5, T12 → `--rows T5 --limit 1`.
    tryCommand: cmd({ ...form, rows: firstRow(f?.rows), limit: 1, ...ns }),
    runCommand: run,
    dryRunCommand: cmd({ ...dry, dryRun: true }),
    mockCommand: ids?.sandbox
      ? cmd({
          ...dry,
          dryRun: true,
          mockTools: true,
          limit: 1,
        })
      : null,
    noSandboxCommand: ids?.sandbox
      ? cmd({
          ...dry,
          dryRun: true,
          noSandbox: true,
          limit: 1,
        })
      : null,
    command: cmd,
    steps: [
      installKeysStep({ install: `pip install ${pipPackages(entry)}`, ids }),
      sandboxStep(ids?.sandbox ?? null),
      agentExampleStep({ entry, lang: "python", ids, scriptName: PY_FILE }),
      runWatchStep(run, ids?.sandbox ? 4 : 3),
    ].filter(Boolean),
  };
}
