// agent.py for an agent harness: `target(row)` runs the CLI once in a fresh
// copy of the user's folder and returns its final answer, so the runner of
// Your code (run_and_upload.py --agent agent.py:target) plans the run, scores
// the tries and uploads them. The server never starts a harness; this is how
// one runs. The command is the one the harness's tile prints. Pure.
import { MODEL_PRICES } from "../declaredUses";
import {
  commandPreview,
  defaultRecipe,
  installLine,
} from "../recipe/recipeModel";
import { RECORD_FILES, parserLines, parserOf } from "./harnessParsers";
import { lit } from "./lines";
import { codeLit } from "./sdkShort";

export const HARNESS_AGENT_FILE = "agent.py";

// Flags only needed by the full standalone trajectory parser (run_and_upload.py).
const STREAM_FLAG_PAIRS = new Set([
  "--llm-history-file",
  "--analytics-log",
  "--chat-history-file",
  "--input-history-file",
]);
const FI_PATH_FLAG_PAIRS = new Set(["--config-file", "--mcp-config", "-o"]);
const STREAM_FLAGS = new Set(["--json", "--no-analytics"]);

/** Strip trajectory/streaming flags that only the full standalone parser reads. */
function plainTextArgv(argv, harnessId) {
  const out = [];
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = argv[i + 1];
    if (arg === "--output-format" && next === "stream-json") {
      i += 1;
      continue;
    }
    if (arg === "--verbose" && harnessId === "claude_code") continue;
    if (STREAM_FLAGS.has(arg)) continue;
    if (STREAM_FLAG_PAIRS.has(arg) && i + 1 < argv.length) {
      i += 1;
      continue;
    }
    if (
      FI_PATH_FLAG_PAIRS.has(arg) &&
      typeof next === "string" &&
      next.startsWith(".fi/")
    ) {
      i += 1;
      continue;
    }
    out.push(arg);
  }
  return out;
}

/**
 * Pure harness spec for the short CLI/SDK/notebook runners: plain-text argv,
 * CLI-relevant env vars (no `.fi/` temp files), install line, and timeout.
 */
export function harnessShortSpec({ entry, recipe } = {}) {
  const r =
    recipe && Object.keys(recipe).length
      ? recipe
      : defaultRecipe(entry ?? { id: "custom_command" }, null);
  const id = entry?.id ?? r.harness ?? "custom_command";
  const { argv, env } = commandPreview(r, { task: "{task}" });
  const cliEnv = Object.fromEntries(
    Object.entries(env).filter(
      ([key, val]) =>
        /^(?!FI_)|^FI_MODEL$/.test(key) &&
        !(typeof val === "string" && val.startsWith(".fi/")),
    ),
  );
  return {
    id,
    name: entry?.name ?? "your harness",
    custom: Boolean(entry?.custom || id === "custom_command"),
    install: installLine(r),
    argv: plainTextArgv(argv, id),
    env: cliEnv,
    timeoutS: Number(r?.budget?.timeout_s) || 600,
  };
}

/**
 * Short ~20-line `agent.py` for `fagi eval run` or `python -m fi.experiments run`:
 * calls the chosen harness CLI once per row and returns its stdout answer.
 */
export function shortHarnessAgentFile({ entry, recipe, inputColumn } = {}) {
  const spec = harnessShortSpec({ entry, recipe });
  const envEntries = Object.entries(spec.env);
  const envConst = envEntries.length
    ? [
        `ENV = {${envEntries.map(([k, v]) => `${codeLit(k)}: ${codeLit(v)}`).join(", ")}}`,
      ]
    : [];
  const envArg = envEntries.length ? ", env={**os.environ, **ENV}" : "";
  const label = spec.custom ? "your command" : spec.name;
  return [
    `# Runs ${label} on one dataset row for \`fagi eval run\` or \`python -m fi.experiments run\`.`,
    "# Edit COMMAND to change the model, permissions or flags; set AGENT_WORKDIR for a repo.",
    "import os",
    "import subprocess",
    "",
    `COMMAND = [${spec.argv.map(codeLit).join(", ")}]`,
    ...envConst,
    `INPUT_COLUMN = ${codeLit(inputColumn || "input")}`,
    'WORKDIR = os.environ.get("AGENT_WORKDIR") or None',
    `TIMEOUT_S = ${spec.timeoutS}`,
    "",
    "",
    "def target(row):",
    '    task = str(row.get(INPUT_COLUMN) or "").strip()',
    "    if not task:",
    '        raise ValueError(f"missing {INPUT_COLUMN}")',
    '    cmd = [part.replace("{task}", task) for part in COMMAND]',
    "    proc = subprocess.run(",
    `        cmd, cwd=WORKDIR${envArg}, stdin=subprocess.DEVNULL,`,
    "        capture_output=True, text=True, timeout=TIMEOUT_S,",
    "    )",
    "    if proc.returncode != 0:",
    '        raise RuntimeError(proc.stderr.strip()[-300:] or f"exit code {proc.returncode}")',
    "    return proc.stdout.strip()",
    "",
  ].join("\n");
}

// OpenHands reads its settings from this file: work in the try's folder (its
// default is a container) and save the steps parse_try() reads.
const openHandsConfig = (recipe, recordFile) =>
  [
    "[core]",
    `max_iterations = ${recipe.budget.max_turns}`,
    'runtime = "local"',
    `save_trajectory_path = ${lit(recordFile)}`,
    `max_budget_per_task = ${recipe.budget.max_cost_usd}`,
    "",
    "[llm]",
    `model = ${lit(recipe.model)}`,
    "",
  ].join("\n");

// Only the variables the CLI itself reads; the others belong to the wrapper
// script of a configured harness.
const CLI_ENV = /^(?!FI_)|^FI_(MODEL|TRACE_FILE)$/;

const pyDict = (value) => {
  const items = Object.entries(value).map(
    ([k, v]) => `    ${lit(k)}: ${lit(v)},`,
  );
  return items.length ? ["{", ...items, "}"].join("\n") : "{}";
};

/** The line that installs the CLI, or null for a custom command. */
export const harnessInstallLine = (entry) =>
  installLine(defaultRecipe(entry, null));

/**
 * @param {{entry: object, inputColumn?: string}} o  the harness's catalog
 *   entry and the dataset column that holds the task
 * @returns {string} agent.py
 */
export function harnessAgentFile({ entry, inputColumn }) {
  const recipe = defaultRecipe(entry, null);
  const { argv, env } = commandPreview(recipe, { task: "{task}" });
  const parser = parserOf(entry?.id, recipe.version);
  const recordFile = RECORD_FILES[parser] ?? null;
  const price = MODEL_PRICES[recipe.model];
  const files =
    parser === "openhands_v0"
      ? { ".fi/openhands.toml": openHandsConfig(recipe, recordFile) }
      : {};
  const cliEnv = Object.fromEntries(
    Object.entries(env).filter(([key]) => CLI_ENV.test(key)),
  );
  return `# Runs ${entry?.name ?? "your harness"} on one dataset row and returns its final answer.
# run_and_upload.py calls target(row) once per row and try, on your machine,
# with the CLI's own sign-in. Edit COMMAND to change the model, tools or limits.
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from datetime import datetime

COMMAND = [  # {task} = the row's task
${argv.map((part) => `    ${lit(part)},`).join("\n")}
]
ENV = ${pyDict(cliEnv)}
FILES = ${pyDict(files)}  # written into each try's folder
INPUT_COLUMN = ${lit(inputColumn || "input")}  # the dataset column that holds the task
# Each try works in a fresh copy of this folder (your repository); unset, an empty one.
WORKDIR = os.environ.get("AGENT_WORKDIR", "")
TIMEOUT_S = ${recipe.budget.timeout_s}
MODEL = ${lit(recipe.model)}
PRICE_PER_1M = {${price ? `${lit(recipe.model)}: (${price[0]}, ${price[1]})` : ""}}  # USD, in and out
RECORD_FILE = ${recordFile ? lit(recordFile) : "None"}  # ${recordFile ? "written by the CLI" : "the CLI prints its steps"}


class Answer:
    """What run_and_upload.py reads: the text, and what the try cost."""

    def __init__(self, text, cost_usd):
        self.text = text
        self.cost_usd = cost_usd


def run_cli(task, folder):
    """([(arrival ns, stdout line)], why it failed or None)."""
    for name, text in FILES.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
            f.write(text)
    try:
        proc = subprocess.Popen(
            [part.replace("{task}", task) for part in COMMAND],
            cwd=folder,
            env={**os.environ, **ENV},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        return [], f"{exc.filename} is not installed or not on PATH"
    lines, errs = [], []

    def read_stdout():
        for line in proc.stdout:
            lines.append((time.time_ns(), line.rstrip("\\n")))

    def read_stderr():
        for line in proc.stderr:
            errs.append(line)
            del errs[:-40]

    readers = [
        threading.Thread(target=read, daemon=True)
        for read in (read_stdout, read_stderr)
    ]
    for reader in readers:
        reader.start()
    error = None
    try:
        proc.wait(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        error = f"no answer in {TIMEOUT_S} s"
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    for reader in readers:
        reader.join(timeout=5)
    if error is None and proc.returncode != 0:
        tail_of_errors = "".join(errs).strip()[-300:]
        error = f"exit code {proc.returncode}: {tail_of_errors}"
    return lines, error


# How this CLI's own record is read
${parserLines(parser).join("\n")}


def record_steps(steps):
    """The steps as spans under the row's trace; a try never fails for them."""
    try:
        from opentelemetry import trace

        emit(trace.get_tracer("agent_harness"), steps)
    except Exception as exc:
        print(f"steps not traced: {type(exc).__name__}: {exc}")


def target(row):
    task = str(row.get(INPUT_COLUMN) or "").strip()
    if not task:
        raise ValueError(f"the row has no {INPUT_COLUMN}")
    folder = tempfile.mkdtemp(prefix="harness-")
    try:
        if WORKDIR:
            shutil.copytree(WORKDIR, folder, dirs_exist_ok=True, symlinks=True)
        os.makedirs(os.path.join(folder, ".fi"), exist_ok=True)
        lines, error = run_cli(task, folder)
        done = parse_try(lines, folder)  # before the folder goes
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    record_steps(done["steps"])
    if error or done["error"]:
        raise RuntimeError(error or done["error"])
    if not done["final"]:
        raise RuntimeError("it finished without an answer")
    return Answer(done["final"], done["cost_usd"])
`;
}
