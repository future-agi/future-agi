#!/usr/bin/env node
/* eslint-env node */
// Replays backend test-client responses through the frontend's own response
// validator and reports where the wire shape drifts from the contract.
//
// Backend CI's shards record one JSON line per JSON response their tests
// received (futureagi/.ci/contract_record.py):
//   {"method": "GET", "path": "/model-hub/experiments/v2/{seg}/", "status": 200, "body": ...}
// The records are redacted before they leave the runner: each path segment
// that is not a contract route word is "{seg}", which findOpenApiEndpoint
// matches like any concrete id (a {param} compiles to [^/]+, and URL
// parsing percent-encodes the braces), and each body string is replaced by
// a value of the same shape.
// Each record becomes the axios-like response validateContractedResponse
// (src/api/contracts/openapi-contract.js) checks in the browser, so the replay
// applies exactly the frontend's rules (x-* extensions, nullability, formats,
// route matching) instead of a port of them.
//
//   node scripts/contract-drift-replay.mjs [--report FILE] INPUT...
//
// INPUT is a .jsonl file or a directory searched for *.jsonl (records) and
// *.stats.json (recorder counts). Report-only: exits 0 whatever drifts, and 2
// only when there is nothing to read or the validator cannot be loaded, so a
// broken pipeline is never mistaken for a clean contract. A Markdown summary
// goes to stdout and, when set, $GITHUB_STEP_SUMMARY; --report writes JSON.
//
// --contract-module FILE replaces the generated contract with FILE (it must
// export OPENAPI_CONTRACT); the tests use it to run the real validator against
// a small fixture contract.
//
// Plain node cannot import openapi-contract.js as it stands: it imports
// "./openapi-contract.generated" without an extension, which only Vite
// resolves. A resolve hook (module.registerHooks, node >= 22.15) adds ".js"
// to extensionless relative imports made from src/api/contracts only. Its
// other import is zod from frontend/node_modules, so `yarn install` is needed.
// import.meta.env is read only by the strict-mode switches, which the replay
// never calls.

import fs from "node:fs";
import * as nodeModule from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const CONTRACTS_DIR = path.resolve(scriptsDir, "../src/api/contracts");
const VALIDATOR = path.join(CONTRACTS_DIR, "openapi-contract.js");
const GENERATED_SPECIFIER = "./openapi-contract.generated";
const SUMMARY_ROWS = 100;
export const EXIT_BROKEN_INPUT = 2;

const ID_SEGMENT =
  /^(?:\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{24,})$/i;

export function normalizePath(requestPath) {
  return requestPath
    .split("/")
    .map((segment) => (ID_SEGMENT.test(segment) ? "{id}" : segment))
    .join("/");
}

// zod issue path -> "results[].price"; array indexes collapse so one drift
// on every row is one entry, not one per row.
export function issuePath(segments = []) {
  let out = "";
  for (const segment of segments) {
    if (typeof segment === "number") out += "[]";
    else out += out ? `.${segment}` : String(segment);
  }
  return out || "<root>";
}

function contractResolveHook(contractModule) {
  const contractsUrl = pathToFileURL(CONTRACTS_DIR + path.sep).href;
  const override = contractModule
    ? pathToFileURL(path.resolve(contractModule)).href
    : null;
  return function resolve(specifier, context, nextResolve) {
    const fromContracts = Boolean(context.parentURL?.startsWith(contractsUrl));
    if (fromContracts && override && specifier === GENERATED_SPECIFIER) {
      return { url: override, format: "module", shortCircuit: true };
    }
    if (
      fromContracts &&
      specifier.startsWith(".") &&
      !/\.(?:[cm]?js|json)$/.test(specifier)
    ) {
      return nextResolve(`${specifier}.js`, context);
    }
    return nextResolve(specifier, context);
  };
}

export async function loadValidator({ contractModule } = {}) {
  if (typeof nodeModule.registerHooks !== "function") {
    throw new Error(
      `node ${process.version} has no module.registerHooks (needs >= 22.15)`,
    );
  }
  nodeModule.registerHooks({ resolve: contractResolveHook(contractModule) });
  const validator = await import(pathToFileURL(VALIDATOR).href);
  for (const name of ["validateContractedResponse", "findOpenApiEndpoint"]) {
    if (typeof validator[name] !== "function") {
      throw new Error(`${VALIDATOR} does not export ${name}`);
    }
  }
  return validator;
}

export function parseArgs(argv) {
  const options = { inputs: [], report: null, contractModule: null };
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--report" || arg === "--contract-module") {
      const value = argv[index + 1];
      if (!value) throw new Error(`${arg} needs a value`);
      options[arg === "--report" ? "report" : "contractModule"] = value;
      index += 1;
    } else if (arg.startsWith("--")) {
      throw new Error(`unknown option ${arg}`);
    } else {
      options.inputs.push(arg);
    }
  }
  return options;
}

export function collectInputs(args) {
  const records = [];
  const stats = [];
  const problems = [];
  const add = (file) =>
    (file.endsWith(".stats.json") ? stats : records).push(file);
  const walk = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) walk(full);
      else if (entry.name.endsWith(".jsonl") || entry.name.endsWith(".stats.json"))
        add(full);
    }
  };
  for (const arg of args) {
    try {
      if (fs.statSync(arg).isDirectory()) walk(arg);
      else add(arg);
    } catch (error) {
      problems.push(`${arg}: ${error.code || error.message}`);
    }
  }
  records.sort();
  stats.sort();
  return { records, stats, problems };
}

function parseRecord(line) {
  let value;
  try {
    value = JSON.parse(line);
  } catch {
    return null;
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const { method, path: requestPath, status } = value;
  if (
    typeof method !== "string" ||
    typeof requestPath !== "string" ||
    !Number.isInteger(status) ||
    !Object.prototype.hasOwnProperty.call(value, "body")
  ) {
    return null;
  }
  return { method: method.toUpperCase(), path: requestPath, status, body: value.body };
}

function bump(map, key, entry) {
  const existing = map.get(key);
  if (existing) existing.count += 1;
  else map.set(key, { ...entry, count: 1 });
}

const byKey = (...keys) => (a, b) => {
  for (const key of keys) {
    if (a[key] < b[key]) return -1;
    if (a[key] > b[key]) return 1;
  }
  return 0;
};

export function createReplay({ validateContractedResponse, findOpenApiEndpoint }) {
  const totals = {
    records: 0,
    validated: 0,
    passed: 0,
    drift_records: 0,
    skipped_no_schema: 0,
    unmatched_records: 0,
    malformed_lines: 0,
    validator_errors: 0,
  };
  const drift = new Map();
  const unmatched = new Map();
  const failures = new Map();
  const operations = new Set();

  function replayLine(line) {
    if (!line.trim()) return;
    const record = parseRecord(line);
    if (!record) {
      totals.malformed_lines += 1;
      return;
    }
    totals.records += 1;
    const { method, path: requestPath, status, body } = record;
    let result;
    try {
      result = validateContractedResponse({
        config: { url: requestPath, method: method.toLowerCase() },
        status,
        data: body,
      });
    } catch (error) {
      totals.validator_errors += 1;
      let template = "<unmatched>";
      try {
        template = findOpenApiEndpoint(requestPath, method)?.template || template;
      } catch {
        // The matcher threw as well; keep the placeholder.
      }
      const message = `${error?.name || "Error"}: ${error?.message || error}`.slice(0, 300);
      bump(failures, [method, template, status, message].join(" "), {
        method,
        path_template: template,
        status,
        message,
      });
      return;
    }
    if (result.skipped && !result.endpoint) {
      totals.unmatched_records += 1;
      const normalized = normalizePath(requestPath);
      bump(unmatched, `${method} ${normalized}`, { method, path: normalized });
      return;
    }
    if (result.skipped) {
      totals.skipped_no_schema += 1;
      return;
    }
    totals.validated += 1;
    if (result.ok) {
      totals.passed += 1;
      operations.add(`${method} ${result.endpoint.template} ${status}`);
      return;
    }
    totals.drift_records += 1;
    const details = result.error?.details || {};
    const template = details.endpoint || "<unknown>";
    operations.add(`${method} ${template} ${status}`);
    const issue = details.issues?.[0] || {};
    const errorPath = issuePath(issue.path);
    bump(drift, [method, template, status, errorPath].join(" "), {
      key: [method, template, status, errorPath].join(" "),
      method,
      path_template: template,
      status,
      error_path: errorPath,
      code: issue.code || null,
      message: issue.message || result.error?.message || null,
      example_path: normalizePath(requestPath),
    });
  }

  async function readFile(file) {
    const handle = await fs.promises.open(file, "r");
    try {
      for await (const line of handle.readLines()) replayLine(line);
    } finally {
      await handle.close().catch(() => {});
    }
  }

  function report(extra = {}) {
    return {
      schema: 1,
      mode: "report-only",
      ...extra,
      totals,
      distinct_drifts: drift.size,
      unmatched_routes: unmatched.size,
      operations_seen: operations.size,
      drift: [...drift.values()].sort(
        byKey("path_template", "method", "status", "error_path"),
      ),
      unmatched: [...unmatched.values()].sort(byKey("path", "method")),
      validator_errors: [...failures.values()].sort(
        byKey("path_template", "method", "status", "message"),
      ),
    };
  }

  return { replayLine, readFile, report };
}

export function sumRecorderStats(files) {
  const totals = {};
  let unreadable = 0;
  for (const file of files) {
    try {
      const stats = JSON.parse(fs.readFileSync(file, "utf8"));
      for (const [key, value] of Object.entries(stats)) {
        if (key.startsWith("max_") || !Number.isFinite(value)) continue;
        totals[key] = (totals[key] || 0) + value;
      }
    } catch {
      unreadable += 1;
    }
  }
  return { files: files.length, unreadable, ...totals };
}

const cell = (value) => String(value ?? "").replace(/\|/g, "\\|").replace(/\n/g, " ");

export function markdownSummary(report) {
  const { totals, recorder } = report;
  const lines = [
    "### API response drift (report-only)",
    "",
    `Replayed ${totals.records} recorded responses from ${report.inputs.record_files} files ` +
      "through `validateContractedResponse` (frontend/src/api/contracts/openapi-contract.js). " +
      "Nothing here fails the build yet.",
    "",
    "| Result | Responses |",
    "| --- | ---: |",
    `| Matched the contract | ${totals.passed} |`,
    `| Drifted from the contract | ${totals.drift_records} (${report.distinct_drifts} distinct) |`,
    `| No response schema or empty 204 | ${totals.skipped_no_schema} |`,
    `| Route or method not in the contract | ${totals.unmatched_records} (${report.unmatched_routes} routes) |`,
    `| Validator threw | ${totals.validator_errors} |`,
    `| Malformed record lines | ${totals.malformed_lines} |`,
  ];
  if (recorder?.files) {
    lines.push(
      "",
      `Recorder (${recorder.files} processes): ${recorder.recorded || 0} recorded, ` +
        `${recorder.too_large || 0} over the size cap, ${recorder.file_cap || 0} past the file cap, ` +
        `${recorder.decode_errors || 0} undecodable, ${recorder.unserializable || 0} unserializable, ` +
        `${recorder.dropped_secret || 0} dropped by the secret check, ` +
        `${recorder.no_contract || 0} unrecorded (contract unreadable), ` +
        `${recorder.errors || 0} recorder errors.`,
    );
  }
  if (report.drift.length) {
    const shown = report.drift.slice(0, SUMMARY_ROWS);
    lines.push(
      "",
      `#### Drift (${shown.length} of ${report.drift.length})`,
      "",
      "| Method | Path template | Status | Error path | Issue | Responses |",
      "| --- | --- | ---: | --- | --- | ---: |",
      ...shown.map(
        (entry) =>
          `| ${cell(entry.method)} | ${cell(entry.path_template)} | ${entry.status} | ` +
          `${cell(entry.error_path)} | ${cell(entry.message)} | ${entry.count} |`,
      ),
    );
  }
  return `${lines.join("\n")}\n`;
}

export async function main(argv, { env = process.env } = {}) {
  const fail = (message) => {
    process.stderr.write(`contract-drift-replay: ${message}\n`);
    // The CI step does not fail the job (report-only), so annotate it. First
    // line only (a stack goes to stderr), escaped for a workflow command.
    const data = String(message)
      .split("\n", 1)[0]
      .replace(/%/g, "%25")
      .replace(/\r/g, "%0D");
    process.stdout.write(`::warning title=API response drift::replay input broken: ${data}\n`);
    return EXIT_BROKEN_INPUT;
  };
  let options;
  try {
    options = parseArgs(argv);
  } catch (error) {
    return fail(error.message);
  }
  if (!options.inputs.length) return fail("no input given");
  const inputs = collectInputs(options.inputs);
  if (inputs.problems.length) return fail(`unreadable input: ${inputs.problems.join("; ")}`);
  if (!inputs.records.length) return fail("no .jsonl record files in the inputs");

  let validator;
  try {
    validator = await loadValidator({ contractModule: options.contractModule });
  } catch (error) {
    return fail(`could not load the validator: ${error.stack || error}`);
  }
  const replay = createReplay(validator);
  for (const file of inputs.records) {
    try {
      await replay.readFile(file);
    } catch (error) {
      return fail(`could not read ${file}: ${error.code || error.message}`);
    }
  }
  const report = replay.report({
    inputs: { record_files: inputs.records.length, stats_files: inputs.stats.length },
    recorder: sumRecorderStats(inputs.stats),
  });
  if (options.report) {
    try {
      fs.mkdirSync(path.dirname(path.resolve(options.report)), { recursive: true });
      fs.writeFileSync(options.report, `${JSON.stringify(report, null, 2)}\n`);
    } catch (error) {
      return fail(`could not write ${options.report}: ${error.code || error.message}`);
    }
  }
  const summary = markdownSummary(report);
  process.stdout.write(summary);
  if (env.GITHUB_STEP_SUMMARY) {
    try {
      fs.appendFileSync(env.GITHUB_STEP_SUMMARY, summary);
    } catch (error) {
      process.stderr.write(`contract-drift-replay: step summary not written: ${error.code}\n`);
    }
  }
  if (!report.totals.records) {
    process.stdout.write(
      "::warning title=API response drift::The record files hold no responses; is the recorder wired?\n",
    );
  }
  return 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  process.exitCode = await main(process.argv.slice(2));
}
