// TypeScript snippets for `Your code` (R4-SPEC D20, D23; lane Ra). Pure.
//
//   traceUploadScriptTs({entry, ids}) → run_and_upload.ts  (complete file)
//   traceUploadStepsTs → steps
// (dataset integration FE-0: the serve_agent.ts / connect generators are removed.)
//
// The four parts mirror run_and_upload.py with fetch. Framework init lines
// are the ones in unified-docs `integrations/traceai/{mastra, vercel,
// langchain}.mdx`; calls come from catalog `agent` (TS overrides below for
// entries whose catalog call is Python).
import {
  FI_BASE_URL,
  MAX_LINE,
  RUNNER_FILES,
  UPLOAD_HEADER,
  agentSlug,
  runnerCommand,
  commentLines,
  firstRow,
  lit,
} from "./lines";
import {
  agentExampleStep,
  installKeysStep,
  runWatchStep,
  sandboxStep,
} from "./runLocal";

export const TS_FILE = RUNNER_FILES.typescript;

const c = (text, indent = "") => commentLines(text, { prefix: "//", indent });

// Entries whose catalog `agent` is Python: their TypeScript call.
const TS_AGENT = {
  langchain: {
    spec: "src/agent.ts:agent",
    var: "agent",
    call: 'await agent.invoke({ messages: [{ role: "user", content: text }] })',
    output: "out.messages.at(-1).content",
    source: "LangChain.js agents quickstart (createAgent)",
    check: true,
  },
  otel_app: {
    spec: "src/app.ts:target",
    var: "target",
    call: "await target(row)",
    output: "out",
    source: "your function: target(row) => output",
  },
};

/** The TypeScript `agent` block of an entry (catalog, or the override). */
export function tsAgentOf(entry) {
  if (TS_AGENT[entry?.id]) return TS_AGENT[entry.id];
  const a = entry?.agent;
  if (a && entry?.languages?.includes("typescript")) return a;
  return TS_AGENT.otel_app;
}

/**
 * The tracing packages a generated TS file imports (S3 / L3 G4 C4): Mastra's
 * `@traceai/mastra` (with the Mastra observability packages it needs), else
 * `@traceai/fi-core` (`register`), plus `@traceai/langchain` for LangChain.js.
 * Vercel AI traces through fi-core's register + experimental_telemetry in
 * the script path.
 */
export function tsTracePackages(entry) {
  if (entry?.id === "mastra")
    return [
      "@traceai/mastra",
      "@mastra/observability",
      "@mastra/otel-exporter",
    ];
  if (entry?.id === "langchain")
    return ["@traceai/fi-core", "@traceai/langchain"];
  return ["@traceai/fi-core"];
}

export const FRAMEWORK_NPM = Object.freeze({
  mastra: ["@mastra/core", "@ai-sdk/openai", "zod"],
  vercel_ai: ["ai", "@ai-sdk/openai", "zod"],
  langchain: [
    "langchain",
    "@langchain/core",
    "@langchain/langgraph",
    "@langchain/openai",
    "zod",
  ],
});

/** npm packages to install for an entry (Trace + upload + the framework). */
export function npmPackages(entry) {
  const pkgs = new Set(["@traceai/fi-core", "@opentelemetry/api"]);
  (FRAMEWORK_NPM[entry?.id] ?? []).forEach((p) => pkgs.add(p));
  if (entry?.id === "mastra")
    [
      "@traceai/mastra",
      "@mastra/observability",
      "@mastra/otel-exporter",
    ].forEach((p) => pkgs.add(p));
  if (entry?.id === "langchain") pkgs.add("@traceai/langchain");
  pkgs.add("tsx");
  return [...pkgs].join(" ");
}

const isManual = (entry) => entry?.custom === true;

/**
 * The install's trace collector base URL (FI_COLLECTOR_PUBLIC_URL, OTLP/HTTP:
 * http://localhost:4318 on Standalone), baked in as the FI_TRACES_URL default
 * when it is known. @traceai/fi-core posts spans to <base>/tracer/v1/traces,
 * which the collector serves and the API at FI_BASE_URL does not. Only a
 * plain http(s) origin is kept: a placeholder or anything odd bakes in nothing.
 */
function collectorBase(url) {
  const text = String(url ?? "").trim();
  if (!/^https?:\/\/[A-Za-z0-9.\-[\]:]+\/?$/.test(text)) return "";
  return text.replace(/\/$/, "");
}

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

/** Framework lines of run_and_upload.ts: imports, after-register, wrap. */
function frameworkTs(entry) {
  if (entry?.id === "mastra")
    return {
      imports: [
        'import { Mastra } from "@mastra/core";',
        'import { createFIObservability } from "@traceai/mastra";',
      ],
      // Mastra traces through its instance (docs: traceai/mastra).
      wrap: [
        "  const observability = createFIObservability({ serviceName: PROJECT_NAME });",
        "  const mastra = new Mastra({ agents: { agent: loaded }, observability });",
        '  const agent = mastra.getAgent("agent");',
      ],
      shutdown: ["  await observability.shutdown(); // flushes buffered spans"],
    };
  if (entry?.id === "langchain")
    return {
      imports: [
        'import { LangChainInstrumentation } from "@traceai/langchain";',
        'import * as CallbackManagerModule from "langchain/callbacks";',
      ],
      afterRegister: [
        "  const lcInstrumentation = new LangChainInstrumentation({",
        "    tracerProvider: tracerProvider,",
        "  });",
        "  lcInstrumentation.manuallyInstrument(CallbackManagerModule);",
      ],
    };
  if (entry?.id === "vercel_ai")
    return {
      notes: c(
        "Vercel AI SDK: your generateText / streamText call needs experimental_telemetry: { isEnabled: true } (docs: traceai/vercel); its spans use the global tracer this script registers.",
      ),
    };
  return {};
}

/**
 * The registered run protocol (run_and_upload.ts): one call helper, the
 * dataset version that gives each row its example id, a snapshot when rows
 * are missing from it, and --rows. Every URL is spelled out in full.
 */
const TS_PROTOCOL = Object.freeze([
  "function fail(message: string): never {",
  "  throw new Error(message);",
  "}",
  "",
  "function reportFailure(err: unknown) {",
  '  const line = errorMessage(err).replace(/\\s+/g, " ").trim() || "Runner failed";',
  "  // On a pipe stderr is asynchronous; exit only after the whole line is written.",
  "  process.stderr.write(`${line}\\n`, () => process.exit(1));",
  "}",
  "",
  "function errorMessage(err: unknown): string {",
  "  try {",
  "    const message = err instanceof Error ? err.message : String(err);",
  '    if (typeof message === "string") return message;',
  "  } catch {",
  "    // A thrown value may not be convertible to text.",
  "  }",
  '  return "Runner failed";',
  "}",
  "",
  "function parseJsonWithIntegerTrials(text: string) {",
  "  return JSON.parse(text, (",
  "    key: string, value: unknown, context?: { source?: string },",
  "  ) => {",
  '    if (key === "trial_number" && typeof value === "number" &&',
  "        context?.source !== undefined && !/^-?\\d+$/.test(context.source))",
  "      return null;",
  "    return value;",
  "  });",
  "}",
  "",
  "type ItemsPage = { runId: string } | { versionId: string };",
  "type Call = {",
  "  params?: Record<string, unknown>;",
  "  json?: unknown;",
  "  allow?: number[];",
  "  runDetail?: boolean;",
  "  keepJsonText?: boolean;",
  "  itemsPage?: ItemsPage;",
  "  unreadableReply?: () => never;",
  "};",
  "",
  "async function request(method: string, url: string, o: Call) {",
  "  const u = new URL(url);",
  "  for (const [key, value] of Object.entries(o.params ?? {}))",
  "    u.searchParams.set(key, String(value));",
  "  const json = o.json !== undefined;",
  "  const resp = await fetch(u, {",
  "    method,",
  '    headers: json ? { ...HEADERS, "Content-Type": "application/json" } : HEADERS,',
  "    body: json ? JSON.stringify(o.json) : undefined,",
  '    redirect: "manual", // the keys go to FI_BASE_URL only, never on to a redirect',
  "  }).catch((err) => {",
  '    if (o.unreadableReply && err?.cause?.code !== "ECONNREFUSED")',
  "      return o.unreadableReply();",
  "    // Fetch can echo the entire request URL when it rejects URL credentials.",
  "    const reason = u.username || u.password",
  '      ? "remove the username and password from FI_BASE_URL"',
  "      : errorMessage(err);",
  "    return fail(",
  "      `Could not reach FI_BASE_URL (${u.protocol}//${u.host}): ${reason}`,",
  "    );",
  "  });",
  "  return { resp, u };",
  "}",
  "",
  "async function api(method: string, url: string, o: Call = {}) {",
  "  // one Future AGI call: { status, result } (result is the body's `result`)",
  "  const { resp, u } = await request(method, url, o);",
  "  if (resp.status >= 300 && resp.status < 400) {",
  '    let where = "another address";',
  "    try {",
  '      const to = new URL(resp.headers.get("location") ?? "", u);',
  "      where = `${to.protocol}//${to.host}`;",
  "    } catch {}",
  "    fail(",
  "      `FI_BASE_URL answered ${resp.status} with a redirect to ${where}; ` +",
  '        "set FI_BASE_URL to the address it points to",',
  "    );",
  "  }",
  "  if (o.runDetail) {",
  "    // The run reader handles HTTP errors and malformed success bodies itself.",
  "    const body = resp.ok ? await resp.json().catch(() => null) : null;",
  "    return { status: resp.status, result: body?.result };",
  "  }",
  "  if (o.allow?.includes(resp.status)) {",
  "    // an answer the caller handles: its status and the server's message",
  "    const body = await resp.json().catch(() => null);",
  '    const message = typeof body?.message === "string" && body.message;',
  '    return { status: resp.status, result: null, detail: message || "conflict" };',
  "  }",
  "  const call = `${method} ${u.pathname}`;",
  "  if (!resp.ok) fail(`${call}: ${resp.status} ${await resp.text()}`);",
  "  const page = o.itemsPage;",
  "  const reply = await (async () => {",
  "    if (page) {",
  "      const bytes = await resp.arrayBuffer();",
  "      // Preserve a BOM so JSON.parse rejects it, as the Python reader does.",
  '      const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });',
  "      const text = decoder.decode(bytes);",
  '      if ("runId" in page) return { body: parseJsonWithIntegerTrials(text) };',
  "      return { body: JSON.parse(text) };",
  "    }",
  "    if (!o.keepJsonText) return { body: await resp.json() };",
  "    const text = await resp.text();",
  "    return { body: JSON.parse(text), text };",
  "  })().catch(() => null);",
  "  const result = reply?.body?.result;",
  '  if (!result || typeof result !== "object" || Array.isArray(result))',
  "    fail(`${call}: invalid response (expected a result object)`);",
  "  if (page) checkItemsPage(result, u.pathname, page);",
  "  return { status: resp.status, result, text: reply?.text };",
  "}",
  "",
  "const RUN_ITEM_STATUSES = new Set([",
  '  "pending", "running", "completed", "failed", "skipped",',
  "]);",
  "",
  "function checkItemsPage(",
  "  page: Record<string, any>, path: string,",
  "  requested: ItemsPage,",
  "): void {",
  "  const invalid = (expected: string) =>",
  "    fail(`GET ${path}: invalid response (expected ${expected})`);",
  '  if (!Array.isArray(page.items) || typeof page.has_more !== "boolean")',
  '    invalid("result.items array and result.has_more boolean");',
  '  const history = "runId" in requested;',
  "  if (history) {",
  '    if (typeof page.run_id !== "string" ||',
  "        page.run_id.toLowerCase() !== requested.runId.toLowerCase())",
  '      invalid("result.run_id matching the requested run");',
  "  } else {",
  "    const id = page.version?.id;",
  "    if (!isUuid(id) || !isUuid(requested.versionId) ||",
  "        id.toLowerCase() !== requested.versionId.toLowerCase())",
  '      invalid("result.version.id matching the requested version");',
  "  }",
  "  for (const item of page.items) {",
  '    if (!isObject(item) || typeof item.example_id !== "string")',
  '      invalid("string result.items[].example_id");',
  "    if (!isUuid(item.example_id))",
  '      invalid("UUID result.items[].example_id");',
  "    if (history) {",
  "      const trial = item.trial_number;",
  "      if (!Number.isInteger(trial))",
  '        invalid("integer result.items[].trial_number");',
  "      if (trial < 1 || trial > 2147483647)",
  '        invalid("result.items[].trial_number in 1..2147483647");',
  "      if (!RUN_ITEM_STATUSES.has(item.status))",
  '        invalid("known result.items[].status");',
  "    }",
  "  }",
  "}",
  "",
  "async function latestVersion() {",
  '  // the dataset\'s latest saved version right now; "" when it has none yet',
  "  const { result } = await api(",
  '    "GET",',
  "    `${FI_BASE_URL}/model-hub/datasets/${DATASET_ID}/versions/resolve/`,",
  "    { params: { as_of: new Date().toISOString() }, allow: [404] },",
  "  );",
  '  return result?.version?.id ?? "";',
  "}",
  "",
  "async function exampleIds(",
  "  versionId: string,",
  '  missing = "", // a message: exit with it when the version is gone',
  "): Promise<Map<string, string>> {",
  "  // row id → example id: a version's items name their row in legacy_row",
  "  const ids = new Map<string, string>();",
  "  ITEM_INPUTS.clear();",
  "  const path = `/model-hub/datasets/${DATASET_ID}/versions/${versionId}/`;",
  "  for (let offset = 0; ; offset += 500) {",
  "    const { status, result } = await api(",
  '      "GET",',
  "      `${FI_BASE_URL}${path}`,",
  "      {",
  "        params: { limit: 500, offset }, allow: missing ? [404] : [],",
  "        itemsPage: { versionId },",
  "      },",
  "    );",
  "    if (status === 404) fail(missing);",
  "    const metadata = result.version?.metadata;",
  "    const kind = metadata?.capture ?? metadata?.snapshot_format;",
  "    const names = savedColumnNames(metadata?.columns);",
  "    for (const item of result.items) {",
  "      if (!item.legacy_row) continue;",
  "      const rowId = String(item.legacy_row);",
  "      ids.set(rowId, item.example_id);",
  "      ITEM_INPUTS.set(rowId, {",
  "        kind, names, columnOrder: metadata?.column_order, input: item.input,",
  "      });",
  "    }",
  "    if (!result.has_more) return ids;",
  "  }",
  "}",
  "",
  "function savedColumnNames(columns: unknown): ColumnNames | undefined {",
  "  if (!Array.isArray(columns)) return undefined;",
  "  const names: ColumnNames = new Map();",
  "  for (const col of columns) {",
  '    if (typeof col?.id !== "string" || typeof col.name !== "string")',
  "      return undefined;",
  "    if (names.has(col.id)) return undefined;",
  "    names.set(col.id, col.name);",
  "  }",
  "  return names;",
  "}",
  "",
  "function matchesInput(row: Row, columnOrder: string[]): boolean {",
  "  const stored = ITEM_INPUTS.get(row.id);",
  '  if (stored?.kind === "external-runner-v1") {',
  "    const { id, ...input } = row;",
  "    // Exact equality with the table order also rules out repeats or non-strings.",
  "    return isDeepStrictEqual(stored.columnOrder, columnOrder) &&",
  "      isDeepStrictEqual(stored.input, input);",
  "  }",
  "  const live = LIVE_INPUTS.get(row.id);",
  '  if (stored?.kind !== "dataset-rows-v1" || !stored.names || !live) return false;',
  "  // Compare ids and names in order, just as the agent receives the columns.",
  "  return isDeepStrictEqual([...stored.names], [...live.names]) &&",
  "    isDeepStrictEqual(stored.input, { values: live.values });",
  "}",
  "",
  "const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;",
  "const isUuid = (value: unknown): value is string =>",
  '  typeof value === "string" && value.length === 36 && uuid.test(value);',
  "const runLabel = (runId: string) =>",
  '  isUuid(runId) ? `run ${runId}` : "the requested run";',
  'const RUN_HINT = "check --run, or pass --rows all for a new run";',
  "function runUnavailable(runId: string): never {",
  "  fail(",
  "    `${runLabel(runId)} was not found for these keys, or the dataset version it` +",
  "      ` ran on was deleted: ${RUN_HINT}`,",
  "  );",
  "}",
  "",
  "async function runVersion(",
  "  runId: string,",
  "): Promise<[string, Map<string, string>]> {",
  "  // the version the run --run names ran on, and its row id → example id map",
  "  const label = runLabel(runId);",
  "  const { status, result } = await api(",
  '    "GET",',
  "    `${FI_BASE_URL}/model-hub/experiment-runs/${runId}/`,",
  "    { runDetail: true },",
  "  );",
  "  // A deleted version 404s its runs too.",
  "  if (status >= 400 && status < 500) runUnavailable(runId);",
  "  if (status >= 500)",
  "    fail(",
  "      `could not read ${label} (HTTP ${status}): try again, ` +",
  '        "or pass --rows all for a new run",',
  "    );",
  '  if (!result || typeof result !== "object" || Array.isArray(result))',
  "    fail(`${label} did not return valid run details: ${RUN_HINT}`);",
  "  const id = result.dataset_version_id;",
  "  if (!isUuid(id))",
  "    fail(`${label} did not return a valid dataset version id: ${RUN_HINT}`);",
  "  const dataset = result.dataset_id;",
  '  if (typeof dataset !== "string" || dataset.toLowerCase() !== DATASET_ID.toLowerCase())',
  "    fail(",
  "      `${label} is a run of another dataset, not ${DATASET_ID}: check --run`,",
  "    );",
  "  const version = id.toLowerCase();",
  "  const gone =",
  "    `the dataset version ${label} ran on (${version}) is gone, so its rows` +",
  '    " cannot be matched; pass --rows all for a new run";',
  "  return [version, await exampleIds(version, gone)];",
  "}",
  "",
  "async function saveSnapshot(rows: Row[], parent: string, columnOrder: string[]) {",
  "  // a version of this dataset's rows, so each one gets an example id",
  "  const items = rows.map(({ id, ...input }) => ({ input, legacy_row_id: id }));",
  "  const { result } = await api(",
  '    "POST",',
  "    `${FI_BASE_URL}/model-hub/datasets/${DATASET_ID}/versions/`,",
  "    {",
  "      json: {",
  "        items,",
  "        ...(parent ? { parent_version_id: parent } : {}),",
  '        description: "run_and_upload.ts snapshot",',
  "        // a capture, not a saved version: never the dataset's latest version",
  "        metadata: {",
  '          capture: "external-runner-v1", column_order: columnOrder,',
  "        },",
  "      },",
  "    },",
  "  );",
  "  console.log(`saved the ${rows.length} rows as a snapshot version of this dataset`);",
  "  return result.id;",
  "}",
  "",
  'const ROWS_USAGE = "--rows needs a value: all, failed, new, or a " +',
  '  "comma-separated list of row ids or labels";',
  "",
  "function parseRows(value: unknown): string {",
  '  const which = (Array.isArray(value) ? value.join(",") : String(value ?? "")).trim();',
  '  if (!which.split(",").some((entry) => entry.trim())) fail(ROWS_USAGE);',
  "  return which;",
  "}",
  "",
  "function rowsOption(argv: string[]): string | undefined {",
  "  let which: string | undefined;",
  "  for (let i = 0; i < argv.length; i++) {",
  "    const arg = argv[i];",
  '    if (arg === "--") break;',
  '    if (arg === "--rows") {',
  "      const value = argv[++i];",
  '      if (!value || value.startsWith("--")) fail(ROWS_USAGE);',
  "      which = parseRows(value);",
  '    } else if (arg.startsWith("--rows=")) {',
  '      which = parseRows(arg.slice("--rows=".length));',
  "    }",
  "  }",
  "  return which;",
  "}",
  "",
  "function rowName(value: unknown): string | undefined {",
  '  if (value == null || value === "") return;',
  '  if (typeof value === "string") return value;',
  '  if (typeof value === "number" || typeof value === "boolean") return String(value);',
  "  try { return JSON.stringify(value); } catch { return undefined; }",
  "}",
  "",
  "function isRowList(which: string) {",
  "  // Only a whole value names a mode; entries in a list are row names.",
  '  return which !== "all" && which !== "failed" && which !== "new";',
  "}",
  "",
  "function selectNamedRows(rows: Row[], which: string) {",
  '  const names = which.split(",").map((x) => x.trim().toUpperCase());',
  "  const want = new Set(names.filter(Boolean));",
  "  const numbers = new Set([] as string[]);",
  "  return rows.filter((r, i) => {",
  "    const n = ROW_NUMBERS.get(r) ?? String(i + 1);",
  "    if (numbers.has(n))",
  "      fail(`Two dataset rows have number ${n}; fix or rename the column n.`);",
  "    numbers.add(n);",
  "    // a row answers to its id, its label, its number (12) and T12",
  "    const names = [rowName(r.id), rowName(r.label), n, `T${n}`];",
  "    return names.some((x) => x !== undefined && want.has(x.toUpperCase()));",
  "  });",
  "}",
  "",
  "async function selectRows(rows: Row[], which: string, dry: boolean) {",
  '  if (which === "all") return rows;',
  "  if (!RUN_ID) fail(`--rows ${which} needs --run <earlier run id>`);",
  "  const path = `/model-hub/experiment-runs/${RUN_ID}/items/`;",
  "  const url = `${FI_BASE_URL}${path}`;",
  "  if (dry) {",
  "    console.log(`[dry-run] GET ${url}`);",
  "    console.log(`[dry-run] no items read: every row counts as ${which}`);",
  "    return rows;",
  "  }",
  "  const seen = new Map<string, string[]>(); // example id → its items' statuses",
  "  for (let offset = 0; ; offset += 500) {",
  "    const params = { limit: 500, offset, max_value_bytes: 0 };",
  '    const { status, result } = await api("GET", url, {',
  "      params, allow: [404], itemsPage: { runId: RUN_ID },",
  "    });",
  "    if (status === 404) runUnavailable(RUN_ID);",
  "    for (const item of result.items)",
  "      seen.set(item.example_id, [...(seen.get(item.example_id) ?? []), item.status]);",
  "    if (!result.has_more) break;",
  "  }",
  '  const statusesOf = (r: Row) => seen.get(EXAMPLE_IDS.get(r.id) ?? "") ?? [];',
  '  if (which === "new") return rows.filter((r) => !statusesOf(r).length);',
  '  return rows.filter((r) => statusesOf(r).includes("failed"));',
  "}",
]);

/** experiment.yml, timeouts and costs (run_and_upload.ts). */
const TS_CONFIG = Object.freeze([
  "function scalar(text: string): unknown {",
  "  // a YAML / CLI value: numbers, true/false/null, quoted or bare text",
  "  const t = text.trim();",
  '  if (t === "" || t === "~" || t === "null") return null;',
  "  try {",
  "    return JSON.parse(t);",
  "  } catch {",
  "    return t.replace(/^'|'$/g, \"\");",
  "  }",
  "}",
  "",
  "function readConfig(path: string) {",
  "  // experiment.yml: `key: value`, one level of nested maps, `- item` lists",
  "  const cfg: Record<string, any> = {};",
  "  let parent: string | null = null;",
  '  for (const raw of readFileSync(path, "utf8").split("\\n")) {',
  '    const line = raw.split(" #")[0].trimEnd();',
  '    if (!line.trim() || line.trim().startsWith("#")) continue;',
  '    const nested = raw.startsWith(" ");',
  "    const item = line.trim();",
  '    if (nested && parent && item.startsWith("- ")) {',
  "      if (!Array.isArray(cfg[parent])) cfg[parent] = [];",
  "      cfg[parent].push(scalar(item.slice(2)));",
  "      continue;",
  "    }",
  '    const at = item.indexOf(":");',
  "    const key = item.slice(0, at).trim();",
  "    const value = item.slice(at + 1);",
  "    if (nested && parent) cfg[parent][key] = scalar(value);",
  "    else if (value.trim()) [cfg[key], parent] = [scalar(value), null];",
  "    else [cfg[key], parent] = [{}, key];",
  "  }",
  "  return cfg;",
  "}",
  "",
  "function withTimeout<T>(fn: () => Promise<T>, timeoutS: number): Promise<T> {",
  "  // a try that runs past --timeout-s is recorded as timed out",
  "  if (!timeoutS) return fn();",
  "  return Promise.race([",
  "    fn(),",
  "    new Promise<T>((_, fail) => {",
  "      const t = setTimeout(",
  "        () => fail(new Error(`no answer in ${timeoutS} s`)),",
  "        timeoutS * 1000,",
  "      );",
  "      t.unref?.();",
  "    }),",
  "  ]);",
  "}",
  "",
  "// the USD a try reports (`cost_usd` in its output), for --max-cost-usd",
  "const costOf = (out: any) => Number(out?.cost_usd ?? 0) || 0;",
]);

/** SCORES + score() in the agent module: metrics and per-try scores (TS). */
const TS_SCORES = Object.freeze([
  "function collectionEntries(value: object) {",
  "  // The intrinsics check the internal brand, not Symbol.toStringTag.",
  "  try {",
  "    Map.prototype.has.call(value, undefined);",
  "    return Map.prototype.entries.call(value);",
  "  } catch {}",
  "  try {",
  "    Set.prototype.has.call(value, undefined);",
  "    return Set.prototype.values.call(value);",
  "  } catch {}",
  "}",
  "",
  "function checkedJsonValue(key: string, value: unknown) {",
  "  const nonFinite = Symbol();",
  "  const collections = new WeakSet();",
  "  const check = (_: string, next: any) => {",
  '    if (next && typeof next === "object") {',
  "      let boxed: number | undefined;",
  "      try { boxed = Number.prototype.valueOf.call(next); } catch {}",
  "      if (boxed !== undefined) {",
  "        if (!Number.isFinite(boxed)) throw nonFinite;",
  "        next = +next; // use the same coercion as JSON for a Number object",
  "      } else if (!collections.has(next)) {",
  "        const entries = collectionEntries(next);",
  "        if (entries) {",
  "          collections.add(next);",
  "          for (const entry of entries) JSON.stringify(entry, check);",
  "        }",
  "      }",
  "    }",
  '    if (typeof next === "number" && !Number.isFinite(next)) throw nonFinite;',
  "    return next;",
  "  };",
  "  try {",
  "    // toJSON sees the wire key. Reuse the parsed value, not the agent's object.",
  "    const json = JSON.stringify({ [key]: value }, check);",
  "    const parsed = JSON.parse(json);",
  "    const parsedValue = Object.hasOwn(parsed, key) ? parsed[key] : undefined;",
  "    return { value: parsedValue, nonFinite: false };",
  "  } catch (err) {",
  "    if (err === nonFinite) return { nonFinite: true };",
  "    throw err;",
  "  }",
  "}",
  "",
  'const NON_FINITE_OUTPUT = "output contains a non-finite number";',
  "",
  "async function pinScores(dry: boolean): Promise<Record<string, Metric>> {",
  "  // one metric per SCORES name on this dataset; a same definition is reused",
  "  const metrics: Record<string, Metric> = {};",
  "  if (!score) return metrics;",
  "  const url = `${FI_BASE_URL}/model-hub/datasets/${DATASET_ID}/external-metrics/`;",
  "  for (const [name, kind] of Object.entries(SCORES)) {",
  '    const source_hash = createHash("sha256")',
  "      .update(`${name}:${kind}:${String(score)}`)",
  '      .digest("hex");',
  "    const body = { name, output_type: kind, higher_is_better: true, source_hash };",
  "    if (dry) {",
  "      console.log(`[dry-run] POST ${url}`);",
  "      console.log(JSON.stringify(body, null, 2));",
  "      metrics[name] = {",
  "        metric_id: `${DRY_RUN_VERSION}-${name}`,",
  "        evaluator_version_id: DRY_RUN_VERSION,",
  "      };",
  "      continue;",
  "    }",
  '    const { result } = await api("POST", url, { json: body });',
  "    metrics[name] = {",
  "      metric_id: result.metric_id,",
  "      evaluator_version_id: result.evaluator_version_id,",
  "    };",
  "  }",
  "  return metrics;",
  "}",
  "",
  "async function scoreRow(result: any, row: Row) {",
  "  // your score(row, output) → { name: value }; true / false count as 1.0 / 0.0",
  "  if (!score || result.error) return;",
  "  try {",
  "    const got = (await score(structuredClone(row), result.output)) ?? {};",
  "    result.scores = {};",
  "    for (const [name, kind] of Object.entries(SCORES)) {",
  "      if (!(name in got)) continue;",
  "      const checked = checkedJsonValue(name, got[name]);",
  "      const value = checked.nonFinite ? NaN :",
  '        kind === "pass_fail" ? (checked.value ? 1 : 0) : Number(checked.value);',
  "      if (!Number.isFinite(value)) {",
  "        result.error = result.score_error = `score ${name} is not a finite number`;",
  "        return;",
  "      }",
  "      result.scores[name] = value;",
  "    }",
  "  } catch (err: any) {",
  "    // recorded on the try; the run goes on",
  '    result.score_error = `${err?.name ?? "Error"}: ${err?.message ?? err}`;',
  "  }",
  "  // pass_fail scores decide `passed`, so the pass rate and --fail-under use them",
  '  const checks = Object.keys(SCORES).filter((n) => SCORES[n] === "pass_fail");',
  "  if (!checks.length) return;",
  "  const scores = result.scores ?? {};",
  "  const passed = checks.every((n) => !(n in scores) || Boolean(scores[n]));",
  "  result.passed = passed && !result.score_error;",
  "}",
]);

/** 4. Upload: create the run, its results in batches, then record (TS). */
const TS_UPLOAD = (sb) => [
  "async function send(",
  "  method: string,",
  "  url: string,",
  "  json: unknown,",
  "  dry: boolean,",
  "  allow: number[] = [],",
  ") {",
  "  // --dry-run prints the request (method, URL, JSON body) instead of sending",
  "  if (!dry) return api(method, url, { json, allow });",
  "  printRequest(method, url, json);",
  "  return { status: 0, result: null };",
  "}",
  "",
  "function printRequest(method: string, url: string, json: unknown) {",
  "  console.log(`[dry-run] ${method} ${url}`);",
  "  console.log(JSON.stringify(json, null, 2));",
  "}",
  "",
  "async function createRun(rows: Row[], trials: number, dry: boolean) {",
  "  // the run and its plan, every row × try; before the loop (traces carry RUN_ID)",
  "  const body = {",
  "    run_id: RUN_ID,",
  "    dataset_version_id: VERSION_ID,",
  "    expected_items: rows.flatMap((row) =>",
  "      Array.from({ length: trials }, (_, i) => ({",
  "        example_id: EXAMPLE_IDS.get(row.id),",
  "        trial_number: i + 1,",
  "      })),",
  "    ),",
  "    experiment_id: EXPERIMENT_ID || null,",
  "    evaluator_metric_ids: Object.values(METRICS).map((m) => m.metric_id),",
  "    model_config: {},",
  `    metadata: { runner: ${lit(TS_FILE)}, label: RUN_LABEL },`,
  "  };",
  "  const { status, result } = await send(",
  '    "POST",',
  "    `${FI_BASE_URL}/model-hub/experiment-runs/`,",
  "    body,",
  "    dry,",
  "    [404, 409],",
  "  );",
  "  if (status === 404)",
  "    fail(",
  '      "the dataset version or experiment was not found for these keys" +',
  '        " (check FI_BASE_URL and the keys\' workspace)",',
  "    );",
  "  if (status === 409)",
  "    fail(",
  "      `Run ${RUN_ID} was already used with a different plan:` +",
  '        " pass a new --run (or omit it).",',
  "    );",
  "  if (!result) return;",
  "  const where = [`run ${RUN_ID}`, result.label, result.app_url];",
  '  console.log(where.filter(Boolean).join(" · "));',
  "  // the same --run and plan replays the run; its finished tries stay as they are",
  '  const state = result.status ?? "draft";',
  '  if (state !== "draft")',
  "    fail(",
  "      `run ${RUN_ID} already has results (${state}); omit --run for a new run,` +",
  "        ` or pass --rows failed --run ${RUN_ID} to retry its failed rows`,",
  "    );",
  "}",
  "",
  "function canonicalJsonSize(json: string): number {",
  "  // Count bytes after the server parses and re-encodes compact ASCII JSON.",
  "  const number = /-?\\d+(?:\\.\\d+)?(?:e[+-]\\d+)?/y;",
  "  let size = json.length;",
  "  let inString = false;",
  "  for (let i = 0; i < json.length; i++) {",
  "    const ch = json[i];",
  "    const code = json.charCodeAt(i);",
  "    if (code >= 0x7f) size += 5; // each \\uXXXX is six bytes",
  '    if (inString && ch === "\\\\") i++; // skip escaped quotes and slashes',
  "    else if (ch === '\"') inString = !inString;",
  '    else if (!inString && (ch === "-" || (code >= 48 && code <= 57))) {',
  "      number.lastIndex = i;",
  "      const [token] = number.exec(json)!;",
  "      // Python spells small floats in scientific notation with a padded exponent.",
  "      const py = /^-?0\\.0000/.test(token) ? Number(token).toExponential() : token;",
  "      size += py.length - token.length + (/e-\\d$/.test(py) ? 1 : 0);",
  "      i += token.length - 1;",
  "    }",
  "  }",
  "  return size;",
  "}",
  "",
  "function jsonSize(value: unknown): number {",
  "  return canonicalJsonSize(JSON.stringify(value ?? null));",
  "}",
  "",
  "function shortenText(text: string, limit: number, maxPoints = Infinity): string {",
  "  // Both budgets include the marker, including its JSON escapes.",
  "  const points = Array.from(text);",
  "  const room = maxPoints - Array.from(TRUNCATED).length;",
  "  let lo = 0, hi = Math.max(0, Math.min(points.length, 200_000, limit, room));",
  '  const withMarker = (n: number) => points.slice(0, n).join("") + TRUNCATED;',
  "  const first = withMarker(hi);",
  "  if (jsonSize(first) <= limit) return first;",
  "  while (lo < hi) {",
  "    const mid = Math.floor((lo + hi + 1) / 2);",
  "    if (jsonSize(withMarker(mid)) <= limit) lo = mid;",
  "    else hi = mid - 1;",
  "  }",
  "  return withMarker(lo);",
  "}",
  "",
  "function bounded(value: unknown, limit = MAX_FIELD_BYTES): [unknown, boolean] {",
  "  // [value, false], or [its JSON text cut short, true] when over the cap",
  "  if (jsonSize(value) <= limit) return [value, false];",
  "  return [shortenText(JSON.stringify(value), limit), true];",
  "}",
  "",
  "type ScoreRef = Metric & { status: string; explanation?: string; value?: number };",
  "",
  "function scoreRefs(r: any) {",
  "  // a try's scores, against the metrics pinned when the run was created",
  '  let explanation: string = r.score_error || "";',
  "  const points = Array.from(explanation);",
  "  if (points.length > MAX_EXPLANATION_CHARS) {",
  "    const keep = MAX_EXPLANATION_CHARS - Array.from(TRUNCATED).length;",
  '    explanation = points.slice(0, keep).join("") + TRUNCATED;',
  "  }",
  "  return Object.entries(METRICS).flatMap<ScoreRef>(([name, pin]) => {",
  '    if (explanation) return [{ ...pin, status: "error", explanation }];',
  "    if (r.scores?.[name] === undefined) return [];",
  '    return [{ ...pin, status: "assessed", value: r.scores[name] }];',
  "  });",
  "}",
  "",
  "function boundItem(item: {",
  "  score_refs: ScoreRef[];",
  "  output: unknown;",
  "  error: unknown;",
  "}) {",
  "  let size = jsonSize(item);",
  "  if (size <= MAX_ITEM_BYTES) return false;",
  "  const refs = item.score_refs.filter((ref) => ref.explanation !== undefined);",
  "  const text = refs[0]?.explanation;",
  "  if (text !== undefined) {",
  "    // Error refs share one explanation. Split the remaining room evenly.",
  "    const room = Math.floor((MAX_ITEM_BYTES - size) / refs.length);",
  "    const limit = jsonSize(text) + room;",
  "    const cut = shortenText(text, limit, MAX_EXPLANATION_CHARS);",
  "    for (const ref of refs) ref.explanation = cut;",
  "  }",
  '  for (const key of ["output", "error"] as const) {',
  "    size = jsonSize(item);",
  "    if (size <= MAX_ITEM_BYTES) break;",
  "    if (item[key] == null) continue;",
  "    const limit = jsonSize(item[key]) + MAX_ITEM_BYTES - size;",
  "    [item[key]] = bounded(item[key], limit);",
  "  }",
  "  return true;",
  "}",
  "",
  "function itemOf(r: any) {",
  "  // one try as the run stores it; the same receipt_key makes a resend a no-op",
  "  const exampleId = r.example_id;",
  ...(sb
    ? [
        '  const answer = r.status === "stopped"',
        "    ? { answer: null, end_state: null } : r.output;",
      ]
    : ["  const answer = r.output ?? null;"]),
  "  const status =",
  '    r.status === "stopped" ? "skipped" : r.error ? "failed" : "completed";',
  "  const [output, cut] = bounded(answer);",
  '  const [error, cutError] = bounded(status === "completed" ? null : r.error);',
  "  const item = {",
  "    example_id: exampleId,",
  "    trial_number: r.trial,",
  "    receipt_key: `${exampleId}:${r.trial}`,",
  "    status,",
  "    output,",
  "    error,",
  "    trace_id: r.trace_id ?? null,",
  "    latency_ms: r.latency_ms ?? null,",
  "    cost: r.cost_usd || null,",
  "    score_refs: scoreRefs(r),",
  "  };",
  "  const limit = boundItem(item) ? MAX_ITEM_BYTES : MAX_FIELD_BYTES;",
  "  if (limit === MAX_ITEM_BYTES || cut || cutError)",
  "    console.log(",
  "      `${r.row_id} try ${r.trial}: over ${limit}` +",
  '        " bytes of JSON, uploaded cut short",',
  "    );",
  "  return item;",
  "}",
  "",
  "function batchesOf(items: any[]): any[][] {",
  "  // in order, at most 100 tries and MAX_BATCH_BYTES of JSON per request",
  "  const batches: any[][] = [];",
  "  let batch: any[] = [];",
  '  const empty = 11; // {"items":[]} less the comma the first item does not need',
  "  let size = empty, wireSize = empty;",
  "  for (const item of items) {",
  "    const json = JSON.stringify(item);",
  "    const itemBytes = canonicalJsonSize(json);",
  "    const label = `example ${item.example_id} try ${item.trial_number}`;",
  "    if (itemBytes > MAX_ITEM_BYTES)",
  "      fail(`${label}: result item still exceeds ${MAX_ITEM_BYTES} bytes`);",
  "    if (item.score_refs.some((ref: ScoreRef) =>",
  '      Array.from(ref.explanation ?? "").length > MAX_EXPLANATION_CHARS))',
  "      fail(`${label}: score explanation exceeds ` +",
  "        `${MAX_EXPLANATION_CHARS} code points`);",
  "    const bytes = itemBytes + 1;",
  "    const wireBytes = Buffer.byteLength(json) + 1;",
  "    const full = batch.length === 100 || size + bytes > MAX_BATCH_BYTES",
  "      || wireSize + wireBytes > MAX_BATCH_BYTES;",
  "    if (batch.length && full) {",
  "      batches.push(batch);",
  "      batch = [];",
  "      size = wireSize = empty;",
  "    }",
  "    batch.push(item);",
  "    size += bytes;",
  "    wireSize += wireBytes;",
  "  }",
  "  if (batch.length) batches.push(batch);",
  "  return batches;",
  "}",
  "",
  "function isObject(value: unknown): value is Record<string, any> {",
  '  return !!value && typeof value === "object" && !Array.isArray(value);',
  "}",
  "",
  "async function uploadReply(resp: Response) {",
  "  if (resp.status !== 200) return { why: `HTTP ${resp.status}` };",
  '  const notJson = { why: "the reply is not JSON" };',
  "  let bytes: ArrayBuffer;",
  "  try {",
  "    bytes = await resp.arrayBuffer();",
  "  } catch (err: any) {",
  "    // Fetch exposes zlib decoding failures as the cause of a body read error.",
  "    const code = err?.cause?.code;",
  '    if (typeof code === "string" && code.startsWith("Z_")) return notJson;',
  '    return { why: "no readable reply" };',
  "  }",
  "  let body: unknown;",
  "  try {",
  '    const text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);',
  "    body = parseJsonWithIntegerTrials(text);",
  "  } catch { return notJson; }",
  "  if (!isObject(body) || !isObject(body.result))",
  '    return { why: "the reply is missing result" };',
  "  return { result: body.result };",
  "}",
  "",
  "function runAckError(id: unknown, field: string) {",
  '  if (typeof id !== "string") return `the reply is missing ${field}`;',
  '  if (id.toLowerCase() !== RUN_ID.toLowerCase()) return "the reply names another run";',
  "}",
  "",
  "function batchAckError(result: Record<string, any>, batch: any[]) {",
  '  if (!isObject(result.run)) return "the reply is missing result.run";',
  '  const why = runAckError(result.run.id, "result.run.id");',
  "  if (why) return why;",
  "  const items: unknown = result.items;",
  '  if (!Array.isArray(items)) return "the reply is missing result.items";',
  "  const key = (example: string, trial: number) =>",
  "    JSON.stringify([example.toLowerCase(), trial]);",
  "  const sent = new Set(batch.map((i) => key(i.example_id, i.trial_number)));",
  "  const ack = new Set();",
  "  for (const item of items) {",
  '    if (!isObject(item) || typeof item.example_id !== "string")',
  '      return "the reply is missing result.items[].example_id";',
  "    if (!Number.isInteger(item.trial_number))",
  '      return "the reply is missing result.items[].trial_number";',
  "    ack.add(key(item.example_id, item.trial_number));",
  "  }",
  "  const matched = [...ack].filter((pair) => sent.has(pair)).length;",
  "  if (items.length !== batch.length || matched !== sent.size || matched !== ack.size) {",
  "    const count = items.length > batch.length ? items.length : matched;",
  "    return `the reply acknowledges ${count} of ${batch.length} tries`;",
  "  }",
  "}",
  "",
  "async function upload(results: any[], dry: boolean) {",
  "  // in batches; the run completes itself once every planned try is in",
  "  const url = `${FI_BASE_URL}/model-hub/experiment-runs/${RUN_ID}/results/`;",
  "  const batches = batchesOf(results.map(itemOf));",
  "  let sent = 0;",
  "  for (const [n, items] of batches.entries()) {",
  "    if (dry) {",
  '      printRequest("POST", url, { items });',
  "      continue;",
  "    }",
  "    const refuse = (why: string) => fail(",
  "      `run ${RUN_ID} did not acknowledge batch ${n + 1} of ${batches.length}` +",
  "        ` (${why}); ` +",
  '        "nothing was recorded and no receipt was written",',
  "    );",
  '    const { resp } = await request("POST", url, {',
  '      json: { items }, unreadableReply: () => refuse("no readable reply"),',
  "    });",
  "    // a 409: e.g. a finished try sent again; the run keeps what it has",
  "    if (resp.status === 409) {",
  "      const body = await resp.json().catch(() => null);",
  '      const detail = typeof body?.message === "string" && body.message || "conflict";',
  "      fail(",
  "        `run ${RUN_ID} did not take batch ${n + 1} of ${batches.length}: ${detail}; ` +",
  '          "omit --run for a new run, or pass --rows failed --run " +',
  "          `${RUN_ID} to retry its failed rows`,",
  "      );",
  "    }",
  "    const { result, why } = await uploadReply(resp);",
  "    const error = why ?? batchAckError(result!, items);",
  "    if (error) refuse(error);",
  "    sent += items.length;",
  "    console.log(`uploaded ${sent} of ${results.length}`);",
  "  }",
  "  if (!EXPERIMENT_ID) return;",
  "  const record = `${FI_BASE_URL}/model-hub/experiments/v2/${EXPERIMENT_ID}` +",
  "    `/runs/${RUN_ID}/record/`;",
  '  if (dry) return printRequest("POST", record, {});',
  "  const refuse = (why: string) => fail(",
  "    `run ${RUN_ID} was not confirmed as recorded (${why}); ` +",
  '      "no receipt was written",',
  "  );",
  '  const { resp } = await request("POST", record, {',
  '    json: {}, unreadableReply: () => refuse("no readable reply"),',
  "  });",
  "  const { result, why } = await uploadReply(resp);",
  '  const error = why ?? runAckError(result!.run_id, "result.run_id") ??',
  '    (result!.recorded === true ? undefined : "the reply is missing result.recorded");',
  "  if (error) refuse(error);",
  "}",
];

/** runRows: every row × try, N at a time, until the cost cap (TS). */
const TS_POOL = (v) => [
  "type Job = Readonly<{",
  "  row: Row; rowId: string; exampleId: string | undefined; trial: number;",
  "}>;",
  "",
  `async function runRows(${v}: any, rows: Row[], tracer: any, o: any) {`,
  "  const jobs: Job[] = rows.flatMap((row) => {",
  "    const rowId = row.id;",
  "    const exampleId = EXAMPLE_IDS.get(rowId);",
  "    return Array.from({ length: o.trials || TRIES }, (_, i) => ({",
  "      row, rowId, exampleId, trial: i + 1,",
  "    }));",
  "  });",
  "  const results: any[] = [];",
  "  let spent = 0;",
  "  let next = 0;",
  "  const worker = async () => {",
  "    while (next < jobs.length) {",
  "      const job = jobs[next++];",
  "      if (o.maxCost && spent >= o.maxCost) {",
  "        const error = `stopped: cost cap $${o.maxCost} reached`;",
  '        const stopped = { output: null, error, status: "stopped" };',
  "        const { rowId, exampleId, trial } = job;",
  "        results.push({ row_id: rowId, example_id: exampleId, trial, ...stopped });",
  "        continue;",
  "      }",
  `      const r = await runOne(${v}, job, tracer, o.timeoutS);`,
  "      spent += r.cost_usd;",
  "      results.push(r);",
  "    }",
  "  };",
  "  const n = Math.max(1, Number(o.concurrency) || 1);",
  "  await Promise.all(Array.from({ length: n }, worker));",
  "  console.log(`${results.length} tries · ${n} at a time · $${spent.toFixed(4)}`);",
  "  return results;",
  "}",
];

/**
 * run_and_upload.ts (D23): 1 fetchRows + the version's example ids · 2 loadAgent
 * (+ optional SCORES / score) · 3 the traced loop · 4 create the run, upload its
 * results, record it. Same requests as run_and_upload.py. Lines ≤ 88 characters.
 */
export function traceUploadScriptTs({ entry, ids }) {
  const d = defaults(ids);
  const a = tsAgentOf(entry);
  const fw = frameworkTs(entry);
  const v = a.var || "target";
  const sb = ids?.sandbox ?? null;
  // IT-R2 G1 P3: a task suite's --dry-run sends nothing (no tracer); Mastra
  // exports through its own instance, so it keeps tracing.
  const quiet = Boolean(sb) && entry?.id !== "mastra";
  const L = [];
  L.push(...c(UPLOAD_HEADER));
  L.push(
    "// Set FI_TRACES_URL to the trace collector's base URL to export spans.",
  );
  L.push(
    ...c(
      `${TS_FILE} · run ${d.runLabel} (${entry?.name ?? "your code"}) on "${d.datasetName}"`,
    ),
  );
  const cmd = (rest) =>
    runnerCommand({ lang: "typescript", entry: a.spec, ...rest });
  L.push(`// ${cmd({ limit: 1 })}`);
  if (sb) {
    L.push(`// ${cmd({ dryRun: true, mockTools: true, limit: 1 })}`);
    L.push(`// ${cmd({ dryRun: true, noSandbox: true, limit: 1 })}`);
  } else L.push(`// ${cmd({ dryRun: true, limit: 1 })}`);
  L.push(`// ${cmd({ rows: "failed", trials: 3 })}`);
  L.push(`// npx tsx ${TS_FILE} --config experiment.yml`);
  L.push(
    ...c(
      "Flags as run_and_upload.py: --run --rows all|failed|new|<id or label,…> --limit --trials --concurrency --max-cost-usd --timeout-s --param key=value --config --side-effects real|stubs|dry_run --dry-run --mock-tools --no-sandbox --fail-under.",
    ),
  );
  L.push('import { Buffer } from "node:buffer";');
  L.push('import { createHash } from "node:crypto";');
  L.push('import { readFileSync, writeFileSync } from "node:fs";');
  if (sb) L.push('import { createServer } from "node:http";');
  L.push('import { resolve } from "node:path";');
  L.push('import { pathToFileURL } from "node:url";');
  L.push('import { isDeepStrictEqual } from "node:util";');
  L.push(
    `import { context, propagation${quiet ? ", trace" : ""} } from "@opentelemetry/api";`,
  );
  L.push('import { register, ProjectType } from "@traceai/fi-core";');
  L.push(...(fw.imports ?? []));
  L.push("");
  L.push(`const FI_BASE_URL = process.env.FI_BASE_URL ?? ${lit(FI_BASE_URL)};`);
  if (d.collectorUrl) {
    const single = `const TRACES_URL = (process.env.FI_TRACES_URL ?? "").trim() || ${lit(d.collectorUrl)};`;
    if (single.length <= MAX_LINE) {
      L.push(single);
    } else {
      L.push('const TRACES_URL = (process.env.FI_TRACES_URL ?? "").trim()');
      L.push(`  || ${lit(d.collectorUrl)};`);
    }
  } else {
    L.push(
      'const TRACES_URL = (process.env.FI_TRACES_URL ?? "").trim(); // trace collector',
    );
  }
  L.push(`const DATASET_ID = ${lit(d.datasetId)};`);
  L.push(`const EXPERIMENT_ID = ${lit(d.experimentId)};`);
  L.push(`let RUN_ID = ${lit(d.runId)}; // --run; empty: a new run id`);
  L.push(`const RUN_LABEL = ${lit(d.runLabel)};`);
  L.push(`const PROJECT_NAME = ${lit(`${d.datasetName} · runs`)};`);
  L.push(
    `const INPUT_COLUMN = ${lit(d.inputColumn)}; // from the drawer's mapping`,
  );
  L.push(`const TRIES = ${d.tries}; // tries per row (--trials)`);
  L.push("let PARAMS: Record<string, unknown> = {}; // --param key=value");
  L.push('let SIDE_EFFECTS = "real"; // --side-effects real|stubs|dry_run');
  if (sb) {
    L.push(`let SANDBOX_URL = process.env.${sb.envVar} ?? ""; // ${sb.name}`);
    L.push("let mock: { state: any } | null = null; // --mock-tools");
  }
  L.push(
    'const DRY_RUN_VERSION = "dry-run"; // --dry-run: row ids stand in for example ids',
  );
  L.push('let VERSION_ID = ""; // the dataset version the run is planned on');
  L.push("const MAX_TRIES = 10000; // rows × tries one run plans at most");
  L.push(
    "const MAX_BATCH_BYTES = 1_900_000; // results body cap: 2097152 bytes",
  );
  L.push("const MAX_ITEM_BYTES = 1_048_576; // each result item");
  L.push(
    "const MAX_FIELD_BYTES = 250_000; // output / error cap: 262144 bytes each",
  );
  L.push("const MAX_EXPLANATION_CHARS = 16_384; // each score explanation");
  L.push('const TRUNCATED = " … (truncated)";');
  L.push("let EXAMPLE_IDS = new Map<string, string>(); // row id → example id");
  L.push("type ColumnNames = Map<string, string>;");
  L.push(
    "type LiveInput = { names: ColumnNames; values: Record<string, unknown> };",
  );
  L.push("type ItemInput = {");
  L.push(
    "  kind: unknown; names?: ColumnNames; columnOrder?: unknown; input: unknown;",
  );
  L.push("};");
  L.push("const LIVE_INPUTS = new Map<string, LiveInput>();");
  L.push("const ITEM_INPUTS = new Map<string, ItemInput>();");
  L.push("type Metric = { metric_id: string; evaluator_version_id: string };");
  L.push(
    "let METRICS: Record<string, Metric> = {}; // SCORES name → its metric",
  );
  L.push("const HEADERS = {");
  L.push('  "X-Api-Key": process.env.FI_API_KEY ?? "",');
  L.push('  "X-Secret-Key": process.env.FI_SECRET_KEY ?? "",');
  L.push("};");
  L.push("const argv = process.argv.slice(2);");
  L.push("const valuesOf = (flag: string) =>");
  L.push("  argv.flatMap((x, i) => (x === flag ? [argv[i + 1]] : []));");
  L.push("const valueOf = (flag: string) => valuesOf(flag)[0];");
  L.push("");
  L.push("type Row = { id: string; [column: string]: unknown };");
  L.push("const ROW_NUMBERS = new WeakMap<Row, string>();");
  L.push("");
  L.push(
    "// Reparse already-validated JSON with numeric tokens quoted. JS numbers alone",
  );
  L.push(
    "// cannot distinguish 7 from 7.0 or keep every large integer exact. The agent",
  );
  L.push(
    "// still gets the original parsed row; only the number selector uses this view.",
  );
  L.push("function parseWithQuotedNumbers(text: string) {");
  L.push('  const token = /"|-?[0-9]+(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?/g;');
  L.push("  const parts: string[] = [];");
  L.push("  let start = 0;");
  L.push("  for (let match; (match = token.exec(text)); ) {");
  L.push("    if (match[0] === '\"') {");
  L.push("      let end = token.lastIndex;");
  L.push("      for (; text[end] !== '\"'; end++)");
  L.push(
    '        if (text[end] === "\\\\") end++; // skip an escape inside the string',
  );
  L.push("      token.lastIndex = end + 1;");
  L.push("    } else {");
  L.push('      parts.push(text.slice(start, match.index), `"${match[0]}"`);');
  L.push("      start = token.lastIndex;");
  L.push("    }");
  L.push("  }");
  L.push('  return JSON.parse(parts.join("") + text.slice(start));');
  L.push("}");
  L.push("");
  L.push("function setRowNumber(row: Row, value: unknown) {");
  L.push('  if (typeof value === "string" && /^[1-9][0-9]*$/.test(value))');
  L.push("    ROW_NUMBERS.set(row, value);");
  L.push("}");
  L.push("");
  L.push("// 1. The rows");
  L.push("async function fetchRows(withNumbers: boolean) {");
  L.push("  LIVE_INPUTS.clear();");
  L.push("  const rows: Row[] = [];");
  L.push("  let firstColumns: [string, string][] | undefined;");
  L.push("  let page = 0;");
  L.push("  let totalPages = 1;");
  L.push("  while (page < totalPages) {");
  L.push("    const { result, text } = await api(");
  L.push('      "GET",');
  L.push(
    "      `${FI_BASE_URL}/model-hub/develops/${DATASET_ID}/get-dataset-table/`,",
  );
  L.push("      {");
  L.push("        params: { page_size: 100, current_page_index: page },");
  L.push("        keepJsonText: withNumbers,");
  L.push("      },");
  L.push("    );");
  L.push(
    "    // One entry per column (an identical repeat is skipped), checked against",
  );
  L.push("    // the first page before any name check.");
  L.push("    const listed: [string, string][] = [];");
  L.push(
    "    for (const { id, name } of result.column_config as { id: string; name: string }[])",
  );
  L.push(
    "      if (!listed.some(([i, n]) => i === id && n === name)) listed.push([id, name]);",
  );
  L.push(
    "    if (firstColumns !== undefined && !isDeepStrictEqual(listed, firstColumns))",
  );
  L.push(
    '      fail("Dataset columns changed while reading pages; try again.");',
  );
  L.push("    const names: ColumnNames = new Map();");
  L.push("    const seen = new Set();");
  L.push(
    "    for (const { id, name } of result.column_config as { id: string; name: string }[]) {",
  );
  L.push('      if (name === "id")');
  L.push(
    "        fail('This dataset has a column named \"id\", which the runner uses' +",
  );
  L.push('          " for the row id; rename the column and run again.");');
  L.push("      if (names.has(id)) {");
  L.push("        if (names.get(id) === name) continue;");
  L.push(
    '        fail("This dataset has one column id with two different names; " +',
  );
  L.push('          "fix the column and run again.");');
  L.push("      }");
  L.push("      if (seen.has(name))");
  L.push(
    "        fail(`This dataset has two columns named ${JSON.stringify(name)};` +",
  );
  L.push('          " rename one and run again.");');
  L.push("      seen.add(name);");
  L.push("      names.set(id, name);");
  L.push("    }");
  L.push("    const columns = [...names];");
  L.push("    if (firstColumns === undefined) firstColumns = listed;");
  L.push(
    '    const numberColumn = columns.find(([, name]) => name === "n")?.[0];',
  );
  L.push(
    "    const rawRows = numberColumn !== undefined && text !== undefined",
  );
  L.push("      ? parseWithQuotedNumbers(text).result.table : [];");
  L.push("    for (const [i, row] of result.table.entries()) {");
  L.push("      // Offset pages can overlap if the table changes mid-read.");
  L.push("      if (LIVE_INPUTS.has(row.row_id))");
  L.push('        fail("Dataset rows changed while reading pages " +');
  L.push("          `(repeated row ${row.row_id}); try again.`);");
  L.push("      const values = Object.fromEntries(");
  L.push("        columns.map(([id]) => [id, row[id]?.cell_value ?? null]),");
  L.push("      );");
  L.push("      LIVE_INPUTS.set(row.row_id, { names, values });");
  L.push("      const item = Object.fromEntries(");
  L.push("        columns.map(([id, name]) => [name, values[id]]),");
  L.push("      ) as Row;");
  L.push("      item.id = row.row_id;");
  L.push("      if (numberColumn !== undefined)");
  L.push("        setRowNumber(item, rawRows[i]?.[numberColumn]?.cell_value);");
  L.push("      rows.push(item);");
  L.push("    }");
  L.push("    totalPages = result.metadata.total_pages;");
  L.push("    page += 1;");
  L.push("  }");
  L.push("  // JS can enumerate integer-like keys out of table order.");
  L.push(
    "  return { rows, columnOrder: (firstColumns ?? []).map(([, name]) => name) };",
  );
  L.push("}");
  L.push("");
  L.push(
    'function readSampleRows(withNumbers: boolean, path = "sample_rows.jsonl"): Row[] {',
  );
  L.push('  return readFileSync(path, "utf8")');
  L.push('    .split("\\n")');
  L.push("    .filter((line) => line.trim())");
  L.push("    .map((line) => {");
  L.push("      const row = JSON.parse(line) as Row;");
  L.push('      if (withNumbers) setRowNumber(row, typeof row.n === "number"');
  L.push("        ? parseWithQuotedNumbers(line).n : row.n);");
  L.push("      return row;");
  L.push("    });");
  L.push("}");
  L.push("");
  if (sb) {
    L.push(...c(`Tools in this suite run against ${sb.name}.`));
    L.push("async function startTask(row: Row): Promise<string> {");
    L.push(
      "  // reset the sandbox to this task's start_state; returns its session",
    );
    L.push('  if (!SANDBOX_URL) return ""; // --no-sandbox');
    L.push("  if (mock) {");
    L.push("    mock.state = row.start_state ?? {};");
    L.push('    return "";');
    L.push("  }");
    L.push("  const resp = await fetch(`${SANDBOX_URL}/reset`, {");
    L.push('    method: "POST",');
    L.push('    headers: { "Content-Type": "application/json" },');
    L.push(
      "    body: JSON.stringify({ start_state: row.start_state, side_effects: SIDE_EFFECTS }),",
    );
    L.push("  });");
    L.push("  if (!resp.ok) throw new Error(`sandbox reset: ${resp.status}`);");
    L.push("  return (await resp.json()).session_id;");
    L.push("}");
    L.push("");
    L.push("async function endState(session: string) {");
    L.push("  // what the end-state checks read after your agent finishes");
    L.push(
      "  if (mock || !SANDBOX_URL) return null; // no sandbox: checks are skipped",
    );
    L.push(
      "  const resp = await fetch(`${SANDBOX_URL}/state?session_id=${session}`);",
    );
    L.push("  if (!resp.ok) throw new Error(`sandbox state: ${resp.status}`);");
    L.push("  return resp.json();");
    L.push("}");
    L.push("");
    L.push("function startMockTools(): Promise<string> {");
    L.push(
      "  // --mock-tools: no docker; tools answer from the task's start_state",
    );
    L.push("  mock = { state: {} };");
    L.push("  const server = createServer((req, res) => {");
    L.push('    let raw = "";');
    L.push('    req.on("data", (chunk) => (raw += chunk));');
    L.push('    req.on("end", () => {');
    L.push('      const args = Object.values(JSON.parse(raw || "{}"));');
    L.push(
      '      const [verb, noun] = String(req.url).split("/").pop()!.split(/_(.+)/);',
    );
    L.push("      const rows: any[] = mock?.state?.[`${noun}s`] ?? [];");
    L.push("      const hit = rows.find((r) => args.includes(r.id));");
    L.push(
      '      res.end(JSON.stringify(verb === "lookup" && hit ? hit : { ok: true }));',
    );
    L.push("    });");
    L.push("  });");
    L.push("  server.unref();");
    L.push("  return new Promise((ok) =>");
    L.push("    server.listen(0, () =>");
    L.push("      ok(`http://127.0.0.1:${(server.address() as any).port}`),");
    L.push("    ),");
    L.push("  );");
    L.push("}");
    L.push("");
  }
  L.push(...TS_PROTOCOL);
  L.push("");
  L.push(...TS_CONFIG);
  L.push("");
  L.push("// 2. Your agent");
  L.push(
    "let SCORES: Record<string, string> = {}; // optional export: name → output type",
  );
  L.push(
    "let score: ((row: Row, output: unknown) => any) | null = null; // and score()",
  );
  L.push("");
  L.push("async function loadAgent(spec: string) {");
  L.push("  // `file.ts:export`: the only thing you change (--agent)");
  L.push('  const [file, name] = spec.split(":");');
  L.push("  const mod = await import(pathToFileURL(resolve(file)).href);");
  L.push('  if (mod.PARAMS && typeof mod.PARAMS === "object")');
  L.push(
    "    Object.assign(mod.PARAMS, PARAMS); // --param reaches your module",
  );
  L.push(
    '  // optional: export SCORES = { name: "pass_fail" | "percentage" | "numeric" }',
  );
  L.push(
    "  // and score(row, output) → { name: value }; each name is a metric of the run",
  );
  L.push("  if (mod.SCORES) {");
  L.push('    if (typeof mod.score !== "function")');
  L.push(
    '      fail("SCORES needs a score(row, output) function in the same file.");',
  );
  L.push("    const bad = Object.values(mod.SCORES).find(");
  L.push(
    '      (kind) => !["pass_fail", "percentage", "numeric"].includes(String(kind)),',
  );
  L.push("    );");
  L.push("    if (bad !== undefined)");
  L.push(
    "      fail(`SCORES values are pass_fail, percentage or numeric, not ${bad}`);",
  );
  L.push("    [SCORES, score] = [{ ...mod.SCORES }, mod.score];");
  L.push("  }");
  L.push("  return mod[name];");
  L.push("}");
  L.push("");
  L.push(...TS_SCORES);
  L.push("");
  L.push("// 3. The traced loop");
  if (a.check)
    L.push(
      ...c(
        `check: ${entry?.name} call from ${a.source}; not run by an example`,
      ),
    );
  L.push(...(fw.notes ?? []));
  L.push(
    `async function runOne(${v}: any, job: Job, tracer: any, timeoutS = 0) {`,
  );
  L.push("  const { row: pristine, rowId, exampleId, trial } = job;");
  L.push("  const row = structuredClone(pristine);");
  L.push("  {");
  L.push("    {");
  L.push('      const text = String(row[INPUT_COLUMN] ?? "");');
  if (sb)
    L.push("      const session = await startTask(row); // its start_state");
  L.push("      const bag = propagation.createBaggage({");
  L.push('        "fi.run_id": { value: RUN_ID },');
  L.push('        "fi.row_id": { value: rowId },');
  L.push('        "fi.trial": { value: String(trial) },');
  L.push("      });");
  L.push("      const ctx = propagation.setBaggage(context.active(), bag);");
  L.push("      const attributes: Record<string, string | number> = {");
  L.push('        "fi.run_id": RUN_ID,');
  L.push('        "fi.row_id": rowId,');
  L.push('        "fi.trial": trial,');
  // what the run's trace list joins on (model_hub experiment_run_traces)
  L.push('        "fi.experiment.run_id": RUN_ID,');
  L.push('        "fi.experiment.example_id": exampleId ?? "",');
  L.push('        "fi.experiment.trial": trial,');
  L.push("      };");
  if (isManual(entry))
    L.push(
      '      attributes["graph.node.id"] = "target"; // set graph.node.* per step',
    );
  L.push("      const started = Date.now();");
  L.push("      const runTry = async (traceId: string | null) => {");
  L.push("        try {");
  const call = String(a.call).replace(/^await /, "");
  const outLine = `          const out: any = await withTimeout(async () => ${call}, timeoutS);`;
  if (outLine.length > MAX_LINE) {
    L.push("          const out: any = await withTimeout(");
    L.push(`            async () => ${call},`);
    L.push("            timeoutS,");
    L.push("          );");
  } else L.push(outLine);
  L.push(`          const output = ${a.output};`);
  L.push(
    "          return { output, error: null, traceId, cost: costOf(out) };",
  );
  L.push("        } catch (err) {");
  L.push(
    "          return { output: null, error: String(err), traceId, cost: 0 };",
  );
  L.push("        }");
  L.push("      };");
  L.push("      const done = await context.with(ctx, () =>");
  L.push("        tracer");
  L.push(
    '          ? tracer.startActiveSpan("row", { attributes }, async (span: any) => {',
  );
  L.push("              const traceId = span.spanContext().traceId;");
  L.push("              try {");
  L.push("                return await runTry(traceId);");
  L.push("              } finally {");
  L.push("                span.end();");
  L.push("              }");
  L.push("            })");
  L.push("          : runTry(null),");
  L.push("      );");

  L.push("      const result: any = {");
  L.push("        row_id: rowId,");
  L.push("        example_id: exampleId,");
  L.push("        trial,");
  L.push("        output: done.output,");
  L.push("        error: done.error,");
  L.push("        latency_ms: Date.now() - started,");
  L.push("        trace_id: done.traceId,");
  L.push("        cost_usd: done.cost,");
  L.push("      };");
  if (sb) {
    L.push("      const answer = {");
    L.push("        answer: result.output ?? null,");
    L.push("        end_state: (await endState(session)) ?? null,");
    L.push("      };");
  } else L.push("      const answer = result.output ?? null;");
  L.push(
    "      // Keep the checked snapshot even if a scorer mutates the agent's output.",
  );
  L.push("      let uploadOutput: unknown = null;");
  L.push("      try {");
  L.push('        const checked = checkedJsonValue("output", answer);');
  L.push("        if (checked.nonFinite) result.error = NON_FINITE_OUTPUT;");
  L.push("        else uploadOutput = checked.value ?? null;");
  L.push("      } catch (err) {");
  L.push("        result.error = errorMessage(err);");
  L.push("      }");
  L.push("      await scoreRow(result, pristine);");
  L.push("      result.output = uploadOutput;");
  L.push(
    '      console.log(`${rowId} try ${trial}: ${result.error ? "error" : "ok"}`);',
  );
  L.push("      return result;");
  L.push("    }");
  L.push("  }");
  L.push("}");
  L.push("");
  L.push(...TS_POOL(v));
  L.push("");
  L.push("// 4. Upload");
  L.push(...TS_UPLOAD(sb));
  L.push("");
  L.push("async function main() {");
  L.push("  const cliRows = rowsOption(argv);");
  L.push('  const dryRun = argv.includes("--dry-run");');
  L.push(
    '  const cfg: any = valueOf("--config") ? readConfig(valueOf("--config")!) : {};',
  );
  L.push("  const limits = cfg.limits ?? {};");
  L.push("  const pick = (...vals: unknown[]) =>");
  L.push('    vals.find((x) => x !== undefined && x !== null && x !== "");');
  L.push('  const which = parseRows(pick(cliRows, cfg.rows, "all"));');
  L.push(
    '  RUN_ID = String(pick(valueOf("--run"), cfg.run_id, RUN_ID) ?? "");',
  );
  L.push("  SIDE_EFFECTS = String(");
  L.push(
    '    pick(valueOf("--side-effects"), cfg.safety?.side_effects, "real"),',
  );
  L.push("  );");
  L.push("  PARAMS = { ...(cfg.params ?? {}) };");
  L.push('  for (const pair of valuesOf("--param")) {');
  L.push('    const [key, ...rest] = String(pair).split("=");');
  L.push('    PARAMS[key] = scalar(rest.join("="));');
  L.push("  }");
  L.push("  process.env.FI_PARAMS = JSON.stringify(PARAMS);");
  L.push("  process.env.FI_SIDE_EFFECTS = SIDE_EFFECTS;");
  if (sb) {
    L.push(
      '  if (argv.includes("--no-sandbox")) SANDBOX_URL = ""; // no tool server',
    );
    L.push(
      '  else if (argv.includes("--mock-tools") || (dryRun && !SANDBOX_URL))',
    );
    L.push(
      "    SANDBOX_URL = await startMockTools(); // the 12 tools, no sandbox",
    );
    L.push(`  process.env.${sb.envVar} = SANDBOX_URL; // your tools read it`);
  }
  L.push(
    '  const limit = Number(pick(valueOf("--limit"), cfg.limit)) || undefined;',
  );
  L.push(
    `  const spec = String(pick(valueOf("--agent"), cfg.agent, ${lit(a.spec)}));`,
  );
  L.push(
    '  const trials = Number(pick(valueOf("--trials"), cfg.trials, TRIES));',
  );
  L.push(
    '  const concurrency = Number(pick(valueOf("--concurrency"), limits.concurrency, 1));',
  );
  L.push(
    '  const maxCost = Number(pick(valueOf("--max-cost-usd"), limits.max_cost_usd, 0));',
  );
  L.push(
    '  const timeoutS = Number(pick(valueOf("--timeout-s"), limits.timeout_s, 0));',
  );
  L.push('  const failUnder = pick(valueOf("--fail-under"), cfg.fail_under);');

  L.push(
    '  if (!dryRun && !(HEADERS["X-Api-Key"] && HEADERS["X-Secret-Key"]))',
  );
  L.push(
    '    throw new Error("Set FI_API_KEY and FI_SECRET_KEY in this shell first.");',
  );
  if (sb) {
    L.push('  if (!SANDBOX_URL && !argv.includes("--no-sandbox"))');
    L.push(
      `    throw new Error("Set ${sb.envVar}, or pass --mock-tools or --no-sandbox.");`,
    );
  }
  L.push("  // Validate explicit row numbers before setup or writes.");
  L.push("  const withNumbers = isRowList(which);");
  L.push("  const readRows = () => dryRun");
  L.push("    ? { rows: readSampleRows(withNumbers), columnOrder: [] }");
  L.push("    : fetchRows(withNumbers);");
  L.push("  const earlyTable = withNumbers ? await readRows() : undefined;");
  L.push(
    "  const named = earlyTable && selectNamedRows(earlyTable.rows, which);",
  );
  L.push("  let tracerProvider: any = null;");
  L.push("  let tracer: any = null;");
  L.push("  const tracesUrl = TRACES_URL;");
  L.push("  if (dryRun) {");
  L.push("    // nothing leaves this machine: no traces");
  if (quiet)
    L.push('    tracer = trace.getTracer("dry-run"); // nothing is exported');
  L.push("  } else if (!tracesUrl) {");
  L.push("    console.log(");
  L.push(
    '      "Skipping span export: to export spans, set FI_TRACES_URL to your" +',
  );
  L.push(
    '        " trace collector\'s URL (http://localhost:4318 on a local install).",',
  );
  L.push("    );");
  L.push("  } else {");
  L.push(
    "    // @traceai/fi-core 1.4+ reads FI_TRACES_URL; older versions read FI_BASE_URL.",
  );
  L.push("    const uploadBase = process.env.FI_BASE_URL;");
  L.push("    process.env.FI_TRACES_URL = tracesUrl;");
  L.push("    process.env.FI_BASE_URL = tracesUrl;");
  L.push("    try {");
  L.push("      tracerProvider = register({");
  L.push("        projectType: ProjectType.EXPERIMENT,");
  L.push("        projectName: PROJECT_NAME,");
  L.push("        projectVersionName: RUN_LABEL,");
  L.push("        setGlobalTracerProvider: true,");
  L.push("      });");
  L.push("    } finally {");
  L.push("      if (uploadBase === undefined) delete process.env.FI_BASE_URL;");
  L.push("      else process.env.FI_BASE_URL = uploadBase;");
  L.push("    }");
  if (fw.afterRegister?.length) {
    L.push(...fw.afterRegister.map((x) => `  ${x}`));
  }
  L.push('    tracer = tracerProvider.getTracer("run_and_upload");');
  L.push("  }");
  if (fw.wrap) {
    L.push("  const loaded = await loadAgent(spec);");
    L.push(...fw.wrap);
  } else L.push(`  const ${v} = await loadAgent(spec);`);
  L.push(
    "  const { rows: fetched, columnOrder } = earlyTable ?? await readRows();",
  );
  L.push("  if (dryRun) {");
  L.push("    VERSION_ID = DRY_RUN_VERSION;");
  L.push("    EXAMPLE_IDS = new Map(fetched.map((r) => [r.id, r.id]));");
  L.push('  } else if ((which === "failed" || which === "new") && RUN_ID) {');
  L.push(
    "    // the rows as the --run run planned them, never the latest version",
  );
  L.push("    [VERSION_ID, EXAMPLE_IDS] = await runVersion(RUN_ID);");
  L.push("  } else {");
  L.push("    VERSION_ID = await latestVersion();");
  L.push("    if (VERSION_ID) EXAMPLE_IDS = await exampleIds(VERSION_ID);");
  L.push("  }");
  L.push("  let rows = named ?? await selectRows(fetched, which, dryRun);");
  L.push("  if (limit) rows = rows.slice(0, limit);");
  L.push("  if (!rows.length) {");
  L.push("    console.log(`No rows to run (--rows ${which}).`);");
  L.push("    return;");
  L.push("  }");
  L.push("  // the create route's cap: say so before anything is saved");
  L.push("  if (rows.length * trials > MAX_TRIES)");
  L.push("    fail(");
  L.push(
    "      `${rows.length} rows × ${trials} tries is over ${MAX_TRIES} tries for` +",
  );
  L.push(
    "        ` one run: pass --limit ${Math.floor(MAX_TRIES / trials)} (or fewer --trials)`,",
  );
  L.push("    );");
  L.push("  if (");
  L.push("    !dryRun &&");
  L.push("    (!VERSION_ID || rows.some((r) =>");
  L.push("      !EXAMPLE_IDS.has(r.id) || !matchesInput(r, columnOrder)))");
  L.push("  ) {");
  L.push(
    "    // Snapshot all live rows so --limit N never leaves a partial version.",
  );
  L.push("    const snapshot = fetched.length <= MAX_TRIES ? fetched : rows;");
  L.push(
    "    VERSION_ID = await saveSnapshot(snapshot, VERSION_ID, columnOrder);",
  );
  L.push("    EXAMPLE_IDS = await exampleIds(VERSION_ID);");
  L.push("  }");
  L.push('  if (which === "failed" || which === "new") {');
  L.push(
    "    // a finished item stays as it is: the retry is a new run of these rows",
  );
  L.push("    const earlier = RUN_ID;");
  L.push("    RUN_ID = crypto.randomUUID();");
  L.push(
    "    console.log(`retrying ${rows.length} rows of run ${earlier} as run ${RUN_ID}`);",
  );
  L.push("  }");
  L.push(
    "  if (!RUN_ID) RUN_ID = crypto.randomUUID(); // before the loop: baggage",
  );
  L.push("  METRICS = await pinScores(dryRun);");
  L.push("  await createRun(rows, trials, dryRun);");
  L.push(
    "  if (Object.keys(PARAMS).length) console.log(`params ${JSON.stringify(PARAMS)}`);",
  );
  L.push(
    `  const results = await runRows(${fw.wrap ? "agent" : v}, rows, tracer, {`,
  );
  L.push("    trials,");
  L.push("    concurrency,");
  L.push("    timeoutS,");
  L.push("    maxCost,");
  L.push("  });");
  // A trace export that fails (a wrong FI_TRACES_URL, a collector that is
  // down) must not lose the results: say so, then upload them anyway.
  L.push("  if (tracerProvider) {");
  L.push("    try {");
  L.push("      await tracerProvider.forceFlush();");
  L.push("    } catch (err) {");
  L.push('      const why = String(err).split("\\n")[0];');
  L.push("      console.error(");
  L.push(
    "        `traces not all sent (${why}); uploading the results anyway`,",
  );
  L.push("      );");
  L.push("    }");
  L.push("  }");
  L.push(...(fw.shutdown ?? []));
  L.push("  await upload(results, dryRun);");
  L.push("  if (results.length && !dryRun) acknowledgeUpload(RUN_ID);");
  L.push(
    "  const ok = results.filter((r: any) => !r.error && r.passed !== false);",
  );
  L.push("  const rate = results.length ? ok.length / results.length : 0;");
  L.push("  console.log(`pass rate ${rate.toFixed(2)}`);");
  L.push("  if (failUnder !== undefined && rate < Number(failUnder)) {");
  L.push(
    "    console.error(`pass rate ${rate.toFixed(2)} is below --fail-under ${failUnder}`);",
  );
  L.push("    process.exitCode = 1;");
  L.push("  }");
  L.push("}");
  L.push("");
  L.push("function acknowledgeUpload(runId: string) {");
  L.push("  const path = process.env.FI_UPLOADED_RUN_FILE;");
  L.push('  if (path) writeFileSync(path, `${runId}\\n`, "utf8");');
  L.push("}");
  L.push("");
  L.push("main().catch(reportFailure);");
  return `${L.join("\n")}\n`;
}

/** Trace + upload steps (TypeScript). */
export function traceUploadStepsTs({ entry, ids }) {
  const a = tsAgentOf(entry);
  const file = traceUploadScriptTs({ entry, ids });
  const cmd = (o = {}) =>
    runnerCommand({
      lang: "typescript",
      entry: a.spec,
      sideEffects: ids?.sideEffects,
      ...o,
    });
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
    fileName: TS_FILE,
    file,
    // The collector address baked in as the FI_TRACES_URL default, or "".
    collectorUrl: collectorBase(ids?.collectorUrl),
    // options-truth L3 G4 fix 5: the first picked row (`--rows T5 --limit 1`)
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
      installKeysStep({ install: `npm i ${npmPackages(entry)}`, ids }),
      sandboxStep(ids?.sandbox ?? null),
      agentExampleStep({
        entry: { ...entry, agent: { ...(entry?.agent ?? {}), spec: a.spec } },
        lang: "typescript",
        ids,
        scriptName: TS_FILE,
      }),
      runWatchStep(run, ids?.sandbox ? 4 : 3),
    ].filter(Boolean),
  };
}
