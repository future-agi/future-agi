// The short ways to run your own code on a dataset: one-line CLI commands
// (`fagi`), a Python script of at most 35 lines and a TypeScript script of at
// most 45, both on the SDK's `Client`. The full run_and_upload.* runner
// (python.js / typescript.js) stays for installs without the SDK. Pure.
//
//   cliCommands(ids)            → {local, localPython, platform, upload}
//   shortScript({lang, ...ids}) → {fileName, code, install, runCommand, needs}
//
// `ids`: {datasetId, datasetName, experimentId, runId, runLabel, inputColumn,
// evals, tries, rowIds, baseUrl, target}; `runIdEnv` names the environment
// variable that holds the run's id (CI). A key or secret in `ids` is never read.
import { FI_BASE_URL } from "./lines";

export const CLI_INSTALL = "npm i -g @future-agi/cli";
export const PY_SDK_INSTALL = "pip install -U futureagi";
// `@latest`: without it, npm keeps a project that already has the SDK on its
// saved range (^0.4.0 never reaches 0.5).
export const TS_SDK_INSTALL = "npm i @future-agi/sdk@latest";
export const SHORT_PY_FILE = "run_experiment.py";
export const SHORT_TS_FILE = "run_experiment.ts";
export const RESULTS_FILE = "results.jsonl";
/** The function `fagi eval run` calls once per row. */
export const CLI_TARGET = "agent.py:target";

// The last releases WITHOUT these commands and methods. An older install
// fails with "unknown command" or an AttributeError, so every screen, script
// and notebook that prints them says which version they need.
export const CLI_NEEDS = "Needs fagi newer than 0.3.1 (fagi --version).";
export const PY_SDK_NEEDS = "Needs futureagi newer than 0.9.0.";
export const TS_SDK_NEEDS = "Needs @future-agi/sdk newer than 0.4.0.";

export const CLI_SIGN_IN_LINE =
  "Paste your API key and secret key when asked, or set FI_API_KEY and FI_SECRET_KEY instead.";
export const CLI_TARGET_LINE =
  "target is your Python function: it gets one row as a dictionary and returns the answer. The futureagi package must be installed in the same Python environment.";
export const CLI_RESULTS_LINE =
  'results.jsonl holds one JSON object per line: row_id (the dataset row\'s id) and output, or status: "failed" with error. It may also carry trial_number, latency_ms, cost and trace_id.';

const SDK_DEFAULT_API = "https://api.futureagi.com";
const APP_DEFAULT_URL = "https://app.futureagi.com";
const unitEscape = (c) =>
  c
    .split("")
    .map((u) => `\\u${u.charCodeAt(0).toString(16).padStart(4, "0")}`)
    .join("");

/**
 * A string literal that is valid in Python, TypeScript and a `#` or `//`
 * comment. JSON escapes quotes, backslashes and newlines; the line separators
 * (they end a `//` comment) and the invisible and direction-changing
 * characters are escaped too, so a name can never add or hide code.
 */
export const codeLit = (v) =>
  JSON.stringify(String(v ?? "")).replace(
    /[\p{Cc}\p{Cf}\u2028\u2029]/gu,
    unitEscape,
  );

const listLit = (xs) => `[${xs.map(codeLit).join(", ")}]`;

/** One shell word on one line; quoted unless it is plainly safe bare. */
export function shellArg(v) {
  const s = String(v ?? "")
    // direction controls would show a different command than the one copied
    .replace(/[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g, "")
    .replace(/[\p{Cc}\u2028\u2029]+/gu, " ")
    .trim();
  return /^[A-Za-z0-9_./@][A-Za-z0-9_./@:=%+,-]*$/.test(s)
    ? s
    : `'${s.replace(/'/g, "'\\''")}'`;
}

const clean = (v) => String(v ?? "").trim();
const names = (xs) => [...new Set((xs ?? []).map(clean).filter(Boolean))];
const cleanOrigin = (url) => {
  const text = clean(url);
  if (!/^https?:\/\/[A-Za-z0-9.\-[\]:]+\/?$/.test(text)) return "";
  return text.replace(/\/+$/, "");
};

/** The ids every builder reads, trimmed, with the defaults filled in (pure). */
export function shortIds(p = {}) {
  const base = clean(p.baseUrl ?? FI_BASE_URL).replace(/\/+$/, "");
  return {
    datasetId: clean(p.datasetId),
    datasetName: clean(p.datasetName),
    experimentId: clean(p.experimentId),
    runId: clean(p.runId),
    runLabel: clean(p.runLabel),
    inputColumn: clean(p.inputColumn) || "input",
    evals: names(p.evals),
    rowIds: names(p.rowIds),
    tries: Math.max(1, Math.trunc(Number(p.tries)) || 1),
    runIdEnv: clean(p.runIdEnv),
    // "" when the SDK and the CLI already call this address
    baseUrl: base === SDK_DEFAULT_API ? "" : base,
    appUrl:
      cleanOrigin(p.appUrl) ||
      cleanOrigin(globalThis.location?.origin) ||
      APP_DEFAULT_URL,
    collectorUrl: cleanOrigin(p.collectorUrl),
  };
}

/** The dataset's name for a heading or comment, cut to a readable length. */
export const shortName = (name) =>
  name.length > 48 ? `${name.slice(0, 47)}…` : name;

// ---------------------------------------------------------------- CLI

// `--eval` takes a bare evaluator name; `=`, `,`, a leading `{` or `@` mean
// something else there, so such a name goes in as JSON.
const evalSpec = (name) =>
  /[=,]|^[{@]/.test(name) ? JSON.stringify({ template: name, name }) : name;

/** `fagi auth login`, for this install's API address. */
export function cliSignIn(p = {}) {
  const { baseUrl } = shortIds(p);
  return `fagi auth login${baseUrl ? ` --base-url ${shellArg(baseUrl)}` : ""}`;
}

/**
 * The one-line commands. A word in capitals (DATASET_ID, EVAL_NAME,
 * PROMPT_ID@VERSION:MODEL) is what the page does not know.
 *   local        your Python function on every row, results in a run
 *   localPython  the same through the SDK's own command, without fagi (null
 *                for an existing run: that command would create it again)
 *   platform     a prompt or agent saved in Future AGI, as a new experiment
 *   upload       results you already have
 */
export function cliCommands(p = {}) {
  const { datasetId, experimentId, runId, runLabel, evals, baseUrl } =
    shortIds(p);
  const dataset = datasetId ? shellArg(datasetId) : "DATASET_ID";
  const inExperiment = experimentId
    ? ["--experiment-id", shellArg(experimentId)]
    : [];
  // an existing run is named by its id alone: it knows its experiment
  const inRun = runId ? ["--run-id", shellArg(runId)] : inExperiment;
  const where = ["--dataset-id", dataset, ...inRun];
  const target = shellArg(p.target || CLI_TARGET);
  // `experiments run` refuses to start without an evaluator
  const scored = (evals.length ? evals : ["EVAL_NAME"]).flatMap((e) => [
    "--eval",
    shellArg(evalSpec(e)),
  ]);
  return {
    local: ["fagi eval run", ...where, target].join(" "),
    localPython: runId
      ? null
      : [
          ...(baseUrl ? [`FI_BASE_URL=${shellArg(baseUrl)}`] : []),
          "python -m fi.experiments run",
          target,
          ...where,
          "--upload",
        ].join(" "),
    platform: [
      "fagi experiments run",
      "--dataset",
      dataset,
      "--name",
      shellArg(runLabel || "my experiment"),
      "--source prompt:PROMPT_ID@VERSION:MODEL",
      ...scored,
      "--wait",
    ].join(" "),
    upload: [
      "fagi experiments upload --file",
      RESULTS_FILE,
      // naming the dataset too would ask the server to create the run again
      ...(runId ? inRun : ["--dataset", dataset, ...inExperiment]),
      "--wait",
    ].join(" "),
  };
}

/**
 * How one waiting run is started: `cli` when `fagi eval run` can fill it, else
 * `script`. The CLI runs Python functions, once per row, on every row.
 */
export function shortWayFor({ lang = "python", tries, rowIds } = {}) {
  return lang !== "typescript" &&
    shortIds({ tries }).tries === 1 &&
    !names(rowIds).length
    ? "cli"
    : "script";
}

/**
 * The form's settings a short way leaves out, in words, so a screen can say
 * so (only the full runner has a flag for each).
 * @param {{way: "cli"|"sdk", tries?: number, limits?: object,
 *   params?: object, sandbox?: boolean}} p
 * @returns {string|null} `The cost cap and time limit apply only …`
 */
export function shortWayGapsLine({
  way,
  tries,
  limits,
  params,
  sandbox = false,
} = {}) {
  const l = limits ?? {};
  const gaps = [
    way === "cli" && Number(tries) > 1 ? "tries" : null,
    Number(l.concurrency) > 1 ? "rows at a time" : null,
    Number(l.maxCostUsd ?? l.max_cost_usd) > 0 ? "cost cap" : null,
    Number(l.timeoutS ?? l.timeout_s) > 0 ? "time limit" : null,
    Object.keys(params ?? {}).length ? "changed params" : null,
    sandbox ? "the tool sandbox" : null,
  ].filter(Boolean);
  if (!gaps.length) return null;
  const list =
    gaps.length === 1
      ? gaps[0]
      : `${gaps.slice(0, -1).join(", ")} and ${gaps.at(-1)}`;
  return `This run's settings for ${list} apply only with the standalone script.`;
}

// ------------------------------------------------- shared Python pieces

const hasRun = (ids) => Boolean(ids.runId || ids.runIdEnv);

/** The constants at the top (an existing run needs only its own id). */
export function pyConstants(p) {
  const ids = shortIds(p);
  const existing = hasRun(ids);
  return [
    `DATASET_ID = ${codeLit(ids.datasetId || "YOUR_DATASET_ID")}`,
    ids.runIdEnv
      ? `RUN_ID = os.environ[${codeLit(ids.runIdEnv)}]`
      : ids.runId
        ? `RUN_ID = ${codeLit(ids.runId)}`
        : null,
    !existing && ids.experimentId
      ? `EXPERIMENT_ID = ${codeLit(ids.experimentId)}`
      : null,
    existing ? null : `RUN_LABEL = ${codeLit(ids.runLabel || "my run")}`,
    `INPUT_COLUMN = ${codeLit(ids.inputColumn)}`,
    !existing && ids.evals.length
      ? `EVALS = ${listLit(ids.evals)}  # saved with the run`
      : null,
    ids.rowIds.length ? `ROW_IDS = ${listLit(ids.rowIds)}` : null,
  ].filter(Boolean);
}

export const PY_RUN_AGENT = Object.freeze([
  "def run_agent(row):",
  '    """One dataset row in, its answer out: call your own agent here."""',
  '    return f"Echo: {row[INPUT_COLUMN]}"',
]);

/** Harness constants + `run_agent(row)` for short script and Jupyter notebook. */
export function pyHarnessConstants(harness) {
  if (!harness?.argv?.length) return [];
  const envEntries = Object.entries(harness.env ?? {});
  const timeoutS = Number(harness.timeoutS) || 600;
  return [
    `COMMAND = [${harness.argv.map(codeLit).join(", ")}]`,
    ...(envEntries.length
      ? [
          `ENV = {${envEntries.map(([k, v]) => `${codeLit(k)}: ${codeLit(v)}`).join(", ")}}`,
        ]
      : []),
    'WORKDIR = os.environ.get("AGENT_WORKDIR") or ""',
    `TIMEOUT_S = ${timeoutS}`,
  ];
}

export function pyHarnessRunAgent(harness, fnName = "run_agent") {
  const hasEnv = Object.keys(harness?.env ?? {}).length > 0;
  const mode = harness?.outputMode || "stdout";
  const runBody =
    mode === "mini_traj"
      ? [
          '        traj = os.path.join(tmp, ".fi_traj.json")',
          '        cmd = [p.replace("{task}", task).replace("{traj}", traj) for p in COMMAND]',
          "        proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S)",
          "        if proc.returncode != 0:",
          '            raise RuntimeError((proc.stderr.strip() or proc.stdout.strip())[-300:] or f"exit code {proc.returncode}")',
          '        with open(traj, encoding="utf-8") as f:',
          "            data = json.load(f) or {}",
          '        info = data.get("info") or {}',
          '        status = info.get("exit_status")',
          '        if status not in (None, "Submitted"):',
          '            raise RuntimeError(f"mini exit_status {status}")',
          '        answer = str(info.get("submission") or "").strip()',
          '        if not answer and status == "Submitted":',
          '            msgs = [str(m.get("content") or "").strip() for m in data.get("messages") or [] if m.get("role") == "assistant"]',
          '            answer = next((m for m in reversed(msgs) if m), "Submitted")',
        ]
      : mode === "openhands_traj"
        ? [
            '        traj = os.path.join(tmp, ".fi_traj.json")',
            '        env.update({"WORKSPACE_BASE": tmp, "SAVE_TRAJECTORY_PATH": traj})',
            '        cmd = [p.replace("{task}", task) for p in COMMAND]',
            "        proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S)",
            "        if proc.returncode != 0:",
            '            raise RuntimeError((proc.stderr.strip() or proc.stdout.strip())[-300:] or f"exit code {proc.returncode}")',
            '        with open(traj, encoding="utf-8") as f:',
            "            events = json.load(f)",
            "        if not isinstance(events, list):",
            '            raise RuntimeError("no OpenHands trajectory written")',
            '        state, finished, final_ans, msg_ans = None, False, "", ""',
            "        for ev in events:",
            "            if not isinstance(ev, dict):",
            "                continue",
            '            if ev.get("observation") == "agent_state_changed":',
            '                state = (ev.get("extras") or {}).get("agent_state") or state',
            '            elif ev.get("action") == "change_agent_state":',
            '                state = (ev.get("args") or {}).get("agent_state") or state',
            '            if ev.get("source") == "agent":',
            '                args = ev.get("args") or {}',
            '                if ev.get("action") == "finish":',
            "                    finished = True",
            '                    final_ans = str(args.get("final_thought") or args.get("message") or args.get("thought") or final_ans).strip()',
            '                elif ev.get("action") == "message":',
            '                    msg_ans = str(args.get("content") or msg_ans).strip()',
            '        if state in ("error", "rejected", "paused", "stopped", "rate_limited", "awaiting_user_input", "awaiting_user_confirmation"):',
            '            raise RuntimeError(f"OpenHands ended in state {state}")',
            '        if not finished and state != "finished":',
            '            raise RuntimeError(f"OpenHands did not finish (state={state or \'unknown\'})")',
            "        answer = final_ans or msg_ans",
          ]
        : [
            '        cmd = [p.replace("{task}", task) for p in COMMAND]',
            "        proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S)",
            "        if proc.returncode != 0:",
            '            raise RuntimeError((proc.stderr.strip() or proc.stdout.strip())[-300:] or f"exit code {proc.returncode}")',
            "        answer = proc.stdout.strip()",
          ];
  return [
    "def _copy_workdir(src, dst):",
    "    root = os.path.realpath(src)",
    "    def _excluded(path):",
    "        if path != root and not path.startswith(root + os.sep):",
    "            return True",
    "        rel = os.path.relpath(path, root)",
    '        return any(p == ".git" or p.startswith(".env") for p in rel.split(os.sep) if p not in ("", "."))',
    "    def _ignore(folder, names):",
    "        skip = []",
    "        for n in names:",
    "            p = os.path.join(folder, n)",
    '            if n == ".git" or n.startswith(".env"):',
    "                skip.append(n)",
    "            elif os.path.islink(p):",
    "                if not os.path.exists(p) or os.path.isdir(p) or _excluded(os.path.realpath(p)):",
    "                    skip.append(n)",
    "        return skip",
    "    shutil.copytree(root, dst, dirs_exist_ok=True, symlinks=False, ignore=_ignore)",
    "",
    `def ${fnName}(row):`,
    '    task = str(row.get(INPUT_COLUMN) or "").strip()',
    "    if not task:",
    '        raise ValueError(f"missing {INPUT_COLUMN}")',
    '    env = {k: v for k, v in os.environ.items() if not k.startswith("FI_")}',
    ...(hasEnv ? ["    env.update(ENV)"] : []),
    '    with tempfile.TemporaryDirectory(prefix="harness-") as tmp:',
    "        if WORKDIR:",
    "            _copy_workdir(WORKDIR, tmp)",
    ...runBody,
    "    if not answer:",
    '        raise RuntimeError("finished without an answer")',
    "    return answer",
  ];
}

/** Every page of the dataset (get_examples returns at most 200 rows). */
export function pyFetchRows(p, start = "rows, more = [], True") {
  return [
    start,
    "while more:",
    "    page = client.datasets.get_examples(DATASET_ID, limit=100, offset=len(rows))",
    '    rows, more = rows + page["examples"], page["has_more"] and page["examples"]',
    ...(shortIds(p).rowIds.length
      ? ['rows = [row for row in rows if row["row_id"] in ROW_IDS]']
      : []),
  ];
}

/** Run the agent; a row that raises is uploaded with its error. */
export function pyRunRows(p) {
  const { tries } = shortIds(p);
  return [
    ...(tries > 1
      ? [
          `for row, n in ((row, n) for row in rows for n in range(1, ${tries + 1})):  # ${tries} tries`,
          '    item = {"row_id": row["row_id"], "trial_number": n}',
        ]
      : ["for row in rows:", '    item = {"row_id": row["row_id"]}']),
    "    try:",
    '        item["output"] = run_agent(row["values"])',
    "    except Exception as err:",
    '        item["error"] = repr(err)',
    "    items.append(item)",
  ];
}

export function pyUpload(p, { wait = false } = {}) {
  const ids = shortIds(p);
  const args = hasRun(ids)
    ? ["items", "run_id=RUN_ID"]
    : [
        "items",
        "dataset_id=DATASET_ID",
        ids.experimentId ? "experiment_id=EXPERIMENT_ID" : null,
        "name=RUN_LABEL",
        ids.evals.length ? 'metadata={"evals": EVALS}' : null,
      ].filter(Boolean);
  if (wait) args.push("wait=True");
  const call = "result = client.experiments.upload_results(";
  const line = `${call}${args.join(", ")})`;
  if (line.length <= 88) return [line];
  // two argument lines at most, each within 88 characters
  const first = [];
  while (args.length && `    ${[...first, args[0]].join(", ")},`.length <= 88)
    first.push(args.shift());
  return args.length
    ? [call, `    ${first.join(", ")},`, `    ${args.join(", ")})`]
    : [call, `    ${first.join(", ")})`];
}

/** Point the SDK at this install, unless the shell already does. */
export function pyBaseUrl(p) {
  const { baseUrl } = shortIds(p);
  return baseUrl
    ? [`os.environ.setdefault("FI_BASE_URL", ${codeLit(baseUrl)})`]
    : [];
}

/** Direct link to the run: the server's app_url, else this app's dataset link. */
export function pyResultsUrl(p) {
  const { appUrl } = shortIds(p);
  return `url = result.get("app_url") or f"${appUrl}/dashboard/develop/{DATASET_ID}?tab=experiments&run={result['run_id']}"`;
}

// ------------------------------------------------------ the two scripts

const heading = (ids) =>
  ids.datasetName
    ? `the dataset ${codeLit(shortName(ids.datasetName))}`
    : "your dataset";

/** `run_experiment.py`: short Python script (~30-42 lines), only the SDK. */
export function shortPythonScript(p = {}) {
  const ids = shortIds(p);
  const harness = p.harness?.argv?.length ? p.harness : null;
  const withLabel =
    harness && !ids.runLabel ? { ...p, runLabel: harness.name } : p;
  const env = [
    ...pyBaseUrl(withLabel),
    ...(ids.collectorUrl
      ? [
          `os.environ.setdefault("FI_TRACES_URL", ${codeLit(ids.collectorUrl)})  # for a traced agent`,
        ]
      : []),
  ];
  const subject = harness
    ? harness.custom
      ? "your command"
      : harness.name
    : "your agent";
  const needsJson = harness && harness.outputMode && harness.outputMode !== "stdout";
  const imports = harness
    ? [
        ...(needsJson ? ["import json"] : []),
        "import os",
        "import shutil",
        "import subprocess",
        "import tempfile",
        "",
        "from fi.platform import Client",
      ]
    : [
        ...(env.length || ids.runIdEnv ? ["import os", ""] : []),
        "from fi.platform import Client",
      ];
  return [
    `# Runs ${subject} on ${heading(ids)} and uploads the results.`,
    `# ${PY_SDK_INSTALL} (${PY_SDK_NEEDS.replace(/^Needs futureagi |\.$/g, "")}), then set FI_API_KEY and FI_SECRET_KEY.`,
    ...imports,
    "",
    ...env,
    ...pyConstants(withLabel),
    ...pyHarnessConstants(harness),
    "",
    ...(harness ? pyHarnessRunAgent(harness) : PY_RUN_AGENT),
    "",
    "client = Client()",
    ...pyFetchRows(withLabel, "rows, items, more = [], [], True"),
    ...pyRunRows(withLabel),
    ...pyUpload(withLabel),
    pyResultsUrl(withLabel),
    "print(f\"Uploaded {len(items)} results to run {result['run_id']}\\nResults: {url}\")",
    "",
  ].join("\n");
}

/** `run_experiment.ts`: at most 45 lines, only the SDK. */
export function shortTypescriptScript(p = {}) {
  const ids = shortIds(p);
  const many = ids.tries > 1;
  const existing = hasRun(ids);
  const target = existing
    ? ["runId: RUN_ID"]
    : [
        "datasetId: DATASET_ID",
        ids.experimentId ? "experimentId: EXPERIMENT_ID" : null,
        "name: RUN_LABEL",
        ids.evals.length ? "metadata: { evals: EVALS }" : null,
      ].filter(Boolean);
  const loop = many
    ? [
        "  for (const row of rows) for (let n = 1; n <= TRIES; n += 1) {",
        "    const item: Record<string, unknown> = { row_id: row.row_id, trial_number: n };",
      ]
    : [
        "  for (const row of rows) {",
        "    const item: Record<string, unknown> = { row_id: row.row_id };",
      ];
  return [
    `// Runs your agent on ${heading(ids)} and uploads the results.`,
    `// ${TS_SDK_INSTALL} (${TS_SDK_NEEDS.replace(/^Needs @future-agi\/sdk |\.$/g, "")}), then set FI_API_KEY and FI_SECRET_KEY.`,
    'import { Client } from "@future-agi/sdk";',
    "",
    ...(ids.baseUrl
      ? [`process.env.FI_BASE_URL ??= ${codeLit(ids.baseUrl)};`]
      : []),
    ...(ids.collectorUrl
      ? [
          `process.env.FI_TRACES_URL ??= ${codeLit(ids.collectorUrl)}; // for a traced agent`,
        ]
      : []),
    `const DATASET_ID = ${codeLit(ids.datasetId || "YOUR_DATASET_ID")};`,
    ...(existing
      ? [
          `const RUN_ID = ${ids.runIdEnv ? `process.env.${ids.runIdEnv}` : codeLit(ids.runId)};`,
        ]
      : []),
    ...(!existing && ids.experimentId
      ? [`const EXPERIMENT_ID = ${codeLit(ids.experimentId)};`]
      : []),
    ...(existing
      ? []
      : [`const RUN_LABEL = ${codeLit(ids.runLabel || "my run")};`]),
    `const INPUT_COLUMN = ${codeLit(ids.inputColumn)};`,
    ...(!existing && ids.evals.length
      ? [`const EVALS = ${listLit(ids.evals)}; // saved with the run`]
      : []),
    ...(ids.rowIds.length ? [`const ROW_IDS = ${listLit(ids.rowIds)};`] : []),
    ...(many ? [`const TRIES = ${ids.tries};`] : []),
    "",
    "async function runAgent(row: Record<string, unknown>): Promise<unknown> {",
    "  // one dataset row in, its answer out: call your own agent here",
    "  return `Echo: ${row[INPUT_COLUMN]}`;",
    "}",
    "",
    "async function main() {",
    "  const client = new Client();",
    ids.rowIds.length
      ? "  const { examples } = await client.datasets.getExamples(DATASET_ID);"
      : "  const { examples: rows } = await client.datasets.getExamples(DATASET_ID);",
    ...(ids.rowIds.length
      ? [
          "  const rows = examples.filter((row) => ROW_IDS.includes(row.row_id));",
        ]
      : []),
    "  const items: Record<string, unknown>[] = [];",
    ...loop,
    "    try {",
    "      item.output = await runAgent(row.values);",
    "    } catch (err) {",
    "      item.error = String(err);",
    "    }",
    "    items.push(item);",
    "  }",
    "  const result = await client.experiments.uploadResults(items, {",
    ...target.map((t) => `    ${t},`),
    "  });",
    `  const url = result.app_url || \`${ids.appUrl}/dashboard/develop/\${DATASET_ID}?tab=experiments&run=\${result.run_id}\`;`,
    "  console.log(`Uploaded ${items.length} results to run ${result.run_id}\\nResults: ${url}`);",
    "}",
    "",
    "main().catch((err) => { console.error(err); process.exitCode = 1; });",
    "",
  ].join("\n");
}

/**
 * The snippet shown on screen, which is also the file the download saves.
 * @returns {{lang: string, fileName: string, code: string, install: string,
 *   runCommand: string, needs: string}}
 */
export function shortScript({ lang = "python", ...ids } = {}) {
  return lang === "typescript"
    ? {
        lang,
        fileName: SHORT_TS_FILE,
        code: shortTypescriptScript(ids),
        install: TS_SDK_INSTALL,
        runCommand: `npx tsx ${SHORT_TS_FILE}`,
        needs: TS_SDK_NEEDS,
      }
    : {
        lang: "python",
        fileName: SHORT_PY_FILE,
        code: shortPythonScript(ids),
        install: PY_SDK_INSTALL,
        runCommand: `python ${SHORT_PY_FILE}`,
        needs: PY_SDK_NEEDS,
      };
}
