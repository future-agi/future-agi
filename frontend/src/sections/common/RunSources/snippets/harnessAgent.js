// agent.py for an agent harness: `target(row)` runs the CLI once in a fresh
// copy of the user's folder and returns its final answer, so the runner of
// Your code (run_and_upload.py --agent agent.py:target) plans the run, scores
// the tries and uploads them. The server never starts a harness; this is how
// one runs. The command is the one the harness's tile prints. Pure.
import { MODEL_PRICES } from "../declaredUses";
import {
  BUILTIN_TOOLS,
  asRecipe,
  commandPreview,
  defaultRecipe,
  installLine,
  isOpenHandsV1,
  permissionOf,
  profileOf,
  turnsOf,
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
const STREAM_FLAGS = new Set(["--json"]);
const DQ_ESCAPABLE = new Set(['"', "\\", "$", "`", "\n"]);

/**
 * POSIX-style shell tokenizer for custom commands. Preserves literal backslashes
 * inside double quotes (e.g. `"\d+"`) and throws SyntaxError on unterminated
 * quotes or a dangling trailing backslash.
 */
export function tokenizeCommand(raw) {
  const src = String(raw || "").trim();
  if (!src) return [];
  const out = [];
  let cur = "";
  let quote = null;
  let hasToken = false;
  for (let i = 0; i < src.length; i += 1) {
    const ch = src[i];
    if (quote === "'") {
      if (ch === "'") {
        quote = null;
      } else {
        cur += ch;
      }
    } else if (quote === '"') {
      if (ch === '"') {
        quote = null;
      } else if (ch === "\\") {
        if (i + 1 >= src.length)
          throw new SyntaxError("Unterminated escape in custom command");
        const next = src[i + 1];
        if (DQ_ESCAPABLE.has(next)) {
          if (next !== "\n") cur += next;
          i += 1;
        } else {
          cur += "\\";
        }
      } else {
        cur += ch;
      }
    } else if (ch === "'" || ch === '"') {
      quote = ch;
      hasToken = true;
    } else if (ch === "\\") {
      if (i + 1 >= src.length)
        throw new SyntaxError("Trailing backslash in custom command");
      const next = src[i + 1];
      if (next !== "\n") cur += next;
      i += 1;
      hasToken = true;
    } else if (/\s/.test(ch)) {
      if (hasToken) {
        out.push(cur);
        cur = "";
        hasToken = false;
      }
    } else {
      cur += ch;
      hasToken = true;
    }
  }
  if (quote !== null)
    throw new SyntaxError("Unterminated quote in custom command");
  if (hasToken) out.push(cur);
  return out;
}

/** Strip invalid mini-SWE-agent `-c key=value` flag (`-c` takes a YAML file in v1.17.x). */
function stripInvalidMiniConfigFlag(argv, harnessId) {
  if (harnessId !== "mini_swe_agent") return argv;
  const out = [];
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = argv[i + 1];
    if (arg === "-c" && typeof next === "string" && next.includes("=")) {
      i += 1;
      continue;
    }
    out.push(arg);
  }
  return out;
}

/** Strip trajectory/streaming flags that only the full standalone parser reads. */
function plainTextArgv(argv, harnessId) {
  if (harnessId === "custom_command") return [...argv];
  const out = [];
  let strippedGooseStream = false;
  let strippedCodexJson = false;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const next = argv[i + 1];
    if (arg === "--output-format" && next === "stream-json") {
      if (harnessId === "goose") strippedGooseStream = true;
      i += 1;
      continue;
    }
    if (arg === "--verbose" && harnessId === "claude_code") continue;
    if (STREAM_FLAGS.has(arg)) {
      if (harnessId === "codex_cli" && arg === "--json")
        strippedCodexJson = true;
      continue;
    }
    if (STREAM_FLAG_PAIRS.has(arg) && i + 1 < argv.length) {
      i += 1;
      continue;
    }
    if (
      harnessId === "mini_swe_agent" &&
      arg === "-o" &&
      typeof next === "string" &&
      next.startsWith(".fi/")
    ) {
      // Keep authoritative trajectory output in the per-try temp dir.
      out.push("-o", "{traj}");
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
    if (
      harnessId === "mini_swe_agent" &&
      arg === "-c" &&
      typeof next === "string" &&
      next.includes("=")
    ) {
      i += 1;
      continue;
    }
    out.push(arg);
  }
  // Goose needs --quiet for clean response-only stdout without stream-json.
  if (strippedGooseStream && !out.includes("--quiet")) {
    const runIdx = out.indexOf("run");
    out.splice(runIdx >= 0 ? runIdx + 1 : 1, 0, "--quiet");
  }
  // Codex `exec` refuses non-git directories unless --skip-git-repo-check is set.
  if (strippedCodexJson && !out.includes("--skip-git-repo-check")) {
    const execIdx = out.indexOf("exec");
    out.splice(execIdx >= 0 ? execIdx + 1 : 1, 0, "--skip-git-repo-check");
  }
  return out;
}

function normalizeRecipe(entry, recipe) {
  const base = defaultRecipe(entry ?? { id: "custom_command" }, null);
  if (!recipe || !Object.keys(recipe).length) return base;
  return asRecipe({ ...base, ...recipe, harness: entry?.id ?? recipe.harness ?? base.harness });
}

/**
 * Pure harness spec for the short CLI/SDK/notebook runners: plain-text argv
 * (or authoritative trajectory mode for mini-SWE-agent / OpenHands 0.x),
 * CLI-relevant env vars (no `.fi/` temp files), install line, and timeout.
 */
export function harnessShortSpec({ entry, recipe } = {}) {
  const r = normalizeRecipe(entry, recipe);
  const id = entry?.id ?? r.harness ?? "custom_command";
  const { argv: previewArgv, env } = commandPreview(r, { task: "{task}" });
  let rawArgv = previewArgv;
  let invalidCommand = false;
  if (id === "custom_command") {
    try {
      rawArgv = tokenizeCommand(r?.command || "your-agent --task {task}");
    } catch {
      invalidCommand = true;
      rawArgv = ["your-agent", "--task", "{task}"];
    }
  }
  const argv = plainTextArgv(rawArgv, id);
  const cliEnv = Object.fromEntries(
    Object.entries(env).filter(
      ([key, val]) =>
        /^(?!FI_)|^FI_MODEL$/.test(key) &&
        !(typeof val === "string" && val.startsWith(".fi/")),
    ),
  );
  let outputMode = "stdout";
  if (id === "mini_swe_agent") {
    outputMode = "mini_traj";
  } else if (id === "openhands" && !isOpenHandsV1(r)) {
    // OpenHands 0.x defaults to Docker without .fi/openhands.toml and does not
    // print a final-answer-only stdout: bind local runtime + trajectory in tmp.
    outputMode = "openhands_traj";
    cliEnv.RUNTIME = "local";
    cliEnv.MAX_ITERATIONS = String(turnsOf(r));
  }
  return {
    id,
    name: entry?.name ?? "your harness",
    custom: Boolean(entry?.custom || id === "custom_command"),
    install: installLine(r),
    argv,
    env: cliEnv,
    outputMode,
    invalidCommand,
    timeoutS: Number(r?.budget?.timeout_s) || 600,
  };
}

const DEFAULT_BUILTIN_TOOLS = new Set(
  BUILTIN_TOOLS.filter((t) => t.default).map((t) => t.id),
);

function hasCustomToolRestrictions(recipe, id) {
  if (id === "claude_code") return false;
  const active = new Set(
    BUILTIN_TOOLS.filter((t) => recipe.builtin_tools?.[t.id]).map((t) => t.id),
  );
  if (active.size !== DEFAULT_BUILTIN_TOOLS.size) return true;
  for (const t of DEFAULT_BUILTIN_TOOLS) if (!active.has(t)) return true;
  return false;
}

/**
 * Recipe or harness settings that only the full standalone runner applies.
 * Returns null when the short CLI/SDK runner covers every setting.
 */
export function harnessShortGapsLine({ entry, recipe } = {}) {
  const hasRecipe = Boolean(recipe && Object.keys(recipe).length);
  const r = normalizeRecipe(entry, recipe);
  const id = entry?.id ?? r.harness ?? "custom_command";
  const p = profileOf(id);
  const perm = permissionOf(id, r.permissions);
  const gaps = [];
  if (id === "custom_command" && hasRecipe && r.command) {
    try {
      tokenizeCommand(r.command);
    } catch {
      gaps.push("valid command quoting (check unterminated quotes)");
    }
  }
  if (p.mcp && (r.mcp_servers ?? []).length > 0) gaps.push("MCP servers");
  if (perm.wrapper && r.permissions === "read_only")
    gaps.push("read-only isolation");
  if (hasRecipe && r.instructions && p.instructionsAt !== "--read")
    gaps.push("custom instructions");
  if (
    hasRecipe &&
    Number(r.budget?.max_cost_usd) > 0 &&
    id !== "mini_swe_agent"
  )
    gaps.push("cost cap");
  if (
    hasRecipe &&
    ["codex_cli", "gemini_cli", "mini_swe_agent", "custom_command"].includes(
      id,
    ) &&
    Number(r.budget?.max_turns) > 0
  )
    gaps.push("max turns");
  if (hasRecipe && hasCustomToolRestrictions(r, id))
    gaps.push("built-in tool restrictions");
  if (id === "aider")
    gaps.push("clean final-answer extraction (Aider prints CLI announcements)");
  if (!gaps.length) return null;
  const list =
    gaps.length === 1
      ? gaps[0]
      : `${gaps.slice(0, -1).join(", ")} and ${gaps.at(-1)}`;
  return `For ${list}, use the standalone script below.`;
}

/**
 * Short `agent.py` for `fagi eval run` or `python -m fi.experiments run`:
 * copies WORKDIR safely (excluding `.git`, `.env*`, and escaping symlinks),
 * strips `FI_*` workspace credentials, and validates the harness answer.
 */
export function shortHarnessAgentFile({ entry, recipe, inputColumn } = {}) {
  const spec = harnessShortSpec({ entry, recipe });
  const envEntries = Object.entries(spec.env);
  const envConst = envEntries.length
    ? [
        `ENV = {${envEntries.map(([k, v]) => `${codeLit(k)}: ${codeLit(v)}`).join(", ")}}`,
      ]
    : [];
  const label = spec.custom ? "your command" : spec.name;
  const needsJson = spec.outputMode !== "stdout";
  const runBody =
    spec.outputMode === "mini_traj"
      ? [
          '        traj = os.path.join(tmp, ".fi_traj.json")',
          '        cmd = [p.replace("{task}", task).replace("{traj}", traj) for p in COMMAND]',
          "        proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S)",
          "        if proc.returncode != 0:",
          '            raise RuntimeError(proc.stderr.strip()[-300:] or f"exit code {proc.returncode}")',
          '        with open(traj, encoding="utf-8") as f:',
          '            info = (json.load(f) or {}).get("info") or {}',
          '        if info.get("exit_status") not in (None, "Submitted"):',
          '            raise RuntimeError(f"mini exit_status {info.get(\'exit_status\')}")',
          '        answer = str(info.get("submission") or "").strip()',
        ]
      : spec.outputMode === "openhands_traj"
        ? [
            '        traj = os.path.join(tmp, ".fi_traj.json")',
            '        env.update({"WORKSPACE_BASE": tmp, "SAVE_TRAJECTORY_PATH": traj})',
            '        cmd = [p.replace("{task}", task) for p in COMMAND]',
            "        proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S)",
            "        if proc.returncode != 0:",
            '            raise RuntimeError(proc.stderr.strip()[-300:] or f"exit code {proc.returncode}")',
            '        with open(traj, encoding="utf-8") as f:',
            "            events = json.load(f)",
            '        answer = ""',
            "        for ev in events if isinstance(events, list) else []:",
            '            if ev.get("source") == "agent" and ev.get("action") in ("finish", "message"):',
            '                args = ev.get("args") or {}',
            '                answer = str(args.get("final_thought") or args.get("content") or answer).strip()',
          ]
        : [
            '        cmd = [p.replace("{task}", task) for p in COMMAND]',
            "        proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT_S)",
            "        if proc.returncode != 0:",
            '            raise RuntimeError(proc.stderr.strip()[-300:] or f"exit code {proc.returncode}")',
            "        answer = proc.stdout.strip()",
          ];
  return [
    `# Runs ${label} on one dataset row for \`fagi eval run\` or \`python -m fi.experiments run\`.`,
    "# Edit COMMAND to change the model, permissions or flags; set AGENT_WORKDIR for a repo.",
    ...(needsJson ? ["import json"] : []),
    "import os",
    "import shutil",
    "import subprocess",
    "import tempfile",
    "",
    `COMMAND = [${spec.argv.map(codeLit).join(", ")}]`,
    ...envConst,
    `INPUT_COLUMN = ${codeLit(inputColumn || "input")}`,
    'WORKDIR = os.environ.get("AGENT_WORKDIR") or ""',
    `TIMEOUT_S = ${spec.timeoutS}`,
    "",
    "",
    "def _copy_workdir(src, dst):",
    "    root = os.path.realpath(src)",
    "    def _ignore(folder, names):",
    "        skip = []",
    "        for n in names:",
    "            p = os.path.join(folder, n)",
    '            if n == ".git" or n == ".env" or n.startswith(".env."):',
    "                skip.append(n)",
    "            elif os.path.islink(p):",
    "                t = os.path.realpath(p)",
    "                if not os.path.exists(p) or os.path.isdir(p) or (t != root and not t.startswith(root + os.sep)):",
    "                    skip.append(n)",
    "        return skip",
    "    shutil.copytree(root, dst, dirs_exist_ok=True, symlinks=False, ignore=_ignore)",
    "",
    "",
    "def target(row):",
    '    task = str(row.get(INPUT_COLUMN) or "").strip()',
    "    if not task:",
    '        raise ValueError(f"missing {INPUT_COLUMN}")',
    '    env = {k: v for k, v in os.environ.items() if not k.startswith("FI_")}',
    ...(envEntries.length ? ["    env.update(ENV)"] : []),
    '    with tempfile.TemporaryDirectory(prefix="harness-") as tmp:',
    "        if WORKDIR:",
    "            _copy_workdir(WORKDIR, tmp)",
    ...runBody,
    "    if not answer:",
    '        raise RuntimeError("finished without an answer")',
    "    return answer",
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
  const { argv: rawArgv, env } = commandPreview(recipe, { task: "{task}" });
  const argv = stripInvalidMiniConfigFlag(rawArgv, entry?.id);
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
