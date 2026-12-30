import { Buffer } from "node:buffer";
import { execFile } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import process from "node:process";
import { promisify } from "node:util";
import { describe, expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { traceUploadScript } from "../snippets/python";
import {
  traceUploadScriptTs,
  traceUploadStepsTs,
} from "../snippets/typescript";

const execute = promisify(execFile);

// Where run_and_upload.py and run_and_upload.ts send spans. Both SDKs post
// them to <base>/tracer/v1/traces, and on a self-hosted install that route is
// served by the trace collector (OTLP/HTTP, http://localhost:4318 on
// Standalone), not by the API in FI_BASE_URL.
const IDS = { datasetId: "d1", datasetName: "Set", runLabel: "#1" };
const script = (ids) =>
  traceUploadScript({ entry: catalogEntry("custom_python"), ids });
const tsScript = (ids) =>
  traceUploadScriptTs({ entry: catalogEntry("custom_typescript"), ids });
const SKIP =
  "Skipping span export: to export spans, set FI_TRACES_URL to your trace collector's URL (http://localhost:4318 on a local install).";

describe("run_and_upload.py · trace collector address", () => {
  it("bakes in the install's collector URL as the FI_TRACES_URL default when it is known", () => {
    const file = script({ ...IDS, collectorUrl: "http://localhost:4318" });
    expect(file).toContain(
      'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip() or "http://localhost:4318"',
    );
    expect(file).toContain("    traces_url = TRACES_URL");
  });

  it("reads FI_TRACES_URL alone when the install's collector URL is not known", () => {
    const file = script(IDS);
    expect(file).toContain(
      'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip()  # trace collector',
    );
  });

  it.each([
    ["a placeholder", "YOUR_FI_COLLECTOR_URL"],
    ["the traces placeholder", "YOUR_FI_TRACES_URL"],
    ["a non-http address", "ftp://collector:4318"],
    ["text with a quote", 'http://x" + y'],
  ])("does not bake in %s as the collector URL", (_label, collectorUrl) => {
    const file = script({ ...IDS, collectorUrl });
    expect(file).toContain(
      'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip()  # trace collector',
    );
    expect(file).not.toContain(collectorUrl);
  });

  it("prints exactly one plain skip line that says how to turn span export on", () => {
    // the line is split over two string literals to stay within 88 columns
    const file = script(IDS).replace(/"\n\s+"/g, "");
    expect(file.split(SKIP)).toHaveLength(2);
    expect(file).not.toContain(
      "set FI_TRACES_URL to your trace collector address.",
    );
  });
});

describe("run_and_upload.ts · trace collector address", () => {
  it("bakes in the install's collector URL as the FI_TRACES_URL default when it is known", () => {
    const file = tsScript({ ...IDS, collectorUrl: "http://localhost:4318" });
    expect(file).toContain(
      'const TRACES_URL = (process.env.FI_TRACES_URL ?? "").trim() || "http://localhost:4318";',
    );
    expect(file).toContain("  const tracesUrl = TRACES_URL;");
    expect(
      traceUploadStepsTs({
        entry: catalogEntry("custom_typescript"),
        ids: { ...IDS, collectorUrl: "http://localhost:4318/" },
      }).collectorUrl,
    ).toBe("http://localhost:4318");
  });

  it("wraps long collector URLs to stay within 88 columns", () => {
    const url = "https://collector.my-self-hosted-cluster.example.com:4318";
    const file = tsScript({ ...IDS, collectorUrl: url });
    expect(file).toContain(url);
    const longest = Math.max(...file.split("\n").map((l) => l.length));
    expect(longest).toBeLessThanOrEqual(88);
  });

  it("reads FI_TRACES_URL alone when the install's collector URL is not known", () => {
    const file = tsScript(IDS);
    expect(file).toContain(
      'const TRACES_URL = (process.env.FI_TRACES_URL ?? "").trim(); // trace collector',
    );
  });

  it.each([
    ["a placeholder", "YOUR_FI_COLLECTOR_URL"],
    ["the traces placeholder", "YOUR_FI_TRACES_URL"],
    ["a non-http address", "ftp://collector:4318"],
    ["text with a quote", 'http://x" + y'],
  ])("does not bake in %s as the collector URL", (_label, collectorUrl) => {
    const file = tsScript({ ...IDS, collectorUrl });
    expect(file).toContain(
      'const TRACES_URL = (process.env.FI_TRACES_URL ?? "").trim(); // trace collector',
    );
    expect(file).not.toContain(collectorUrl);
  });

  it("prints exactly one plain skip line that says how to turn span export on", () => {
    const file = tsScript(IDS).replace(/" \+\n\s+"/g, "");
    expect(file.split(SKIP)).toHaveLength(2);
  });

  it("registers traces against collectorUrl and skips register() when unset", async () => {
    const uuid = (n) =>
      `20000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
    const [dsId, verId, rowId, exId] = [1, 2, 3, 4].map(uuid);
    const server = createServer(async (req, res) => {
      const parts = [];
      for await (const c of req) parts.push(c);
      const body = parts.length ? JSON.parse(Buffer.concat(parts)) : undefined;
      const [path] = req.url.split("?");
      const reply = (result, status = 200) => {
        res.writeHead(status, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: status < 400, result }));
      };
      if (req.method === "GET" && path.endsWith("/get-dataset-table/"))
        return reply({
          column_config: [{ id: "c1", name: "question" }],
          table: [{ row_id: rowId, c1: { cell_value: "hi" } }],
          metadata: { total_pages: 1 },
        });
      if (req.method === "GET" && path.endsWith("/versions/resolve/"))
        return reply({ version: { id: verId } });
      if (req.method === "GET" && path.endsWith(`/versions/${verId}/`))
        return reply({
          version: {
            id: verId,
            metadata: {
              capture: "external-runner-v1",
              column_order: ["question"],
            },
          },
          items: [
            { legacy_row: rowId, example_id: exId, input: { question: "hi" } },
          ],
          has_more: false,
        });
      if (req.method === "POST" && path === "/model-hub/experiment-runs/")
        return reply({ id: body.run_id, dataset_version_id: verId }, 201);
      if (req.method === "POST" && path.endsWith("/results/"))
        return reply({
          run: { id: path.split("/").at(-3) },
          items: body.items,
        });
      return reply("unexpected", 500);
    });
    await new Promise((done) => server.listen(0, "127.0.0.1", done));
    const apiUrl = `http://127.0.0.1:${server.address().port}`;
    const dir = mkdtempSync(join(tmpdir(), "ts-traces-url-"));
    try {
      const logFile = join(dir, "register.json");
      const files = {
        "package.json": JSON.stringify({ type: "module" }),
        "src/agent.ts": "export const target = async () => 'ok';",
        "node_modules/@traceai/fi-core/package.json": JSON.stringify({
          name: "@traceai/fi-core",
          type: "module",
          main: "index.js",
        }),
        "node_modules/@traceai/fi-core/index.js": `
          import { writeFileSync } from "node:fs";
          export const ProjectType = { EXPERIMENT: "experiment" };
          export function register() {
            writeFileSync(${JSON.stringify(logFile)}, JSON.stringify({
              traces: process.env.FI_TRACES_URL,
              base: process.env.FI_BASE_URL,
            }));
            const span = { spanContext: () => ({ traceId: "a".repeat(32) }), end() {} };
            return {
              getTracer: () => ({ startActiveSpan: (_n, _o, fn) => fn(span) }),
              forceFlush: async () => {},
            };
          }
        `,
        "node_modules/@opentelemetry/api/package.json": JSON.stringify({
          name: "@opentelemetry/api",
          type: "module",
          main: "index.js",
        }),
        "node_modules/@opentelemetry/api/index.js": `
          export const context = { active: () => ({}), with: (_c, fn) => fn() };
          export const propagation = { createBaggage: (e) => e, setBaggage: (c) => c };
        `,
      };
      for (const [p, text] of Object.entries(files)) {
        mkdirSync(dirname(join(dir, p)), { recursive: true });
        writeFileSync(join(dir, p), text);
      }

      // Case 1: collectorUrl baked in -> register() sees collector URL for both
      // FI_TRACES_URL and FI_BASE_URL, while API requests still hit apiUrl.
      const withCollector = join(dir, "with_collector.ts");
      writeFileSync(
        withCollector,
        tsScript({
          datasetId: dsId,
          datasetName: "Set",
          runLabel: "#1",
          collectorUrl: "http://localhost:4318",
        }),
      );
      await execute(
        process.execPath,
        [
          "--no-warnings",
          "--experimental-strip-types",
          withCollector,
          "--agent",
          join(dir, "src/agent.ts:target"),
        ],
        {
          cwd: dir,
          env: {
            PATH: process.env.PATH,
            FI_BASE_URL: apiUrl,
            FI_API_KEY: "k",
            FI_SECRET_KEY: "s",
          },
          timeout: 10000,
        },
      );
      expect(JSON.parse(readFileSync(logFile, "utf8"))).toEqual({
        traces: "http://localhost:4318",
        base: "http://localhost:4318",
      });

      // Case 2: no collectorUrl & no FI_TRACES_URL -> skips register() cleanly.
      rmSync(logFile, { force: true });
      const withoutCollector = join(dir, "without_collector.ts");
      writeFileSync(
        withoutCollector,
        tsScript({ datasetId: dsId, datasetName: "Set", runLabel: "#1" }),
      );
      const res = await execute(
        process.execPath,
        [
          "--no-warnings",
          "--experimental-strip-types",
          withoutCollector,
          "--agent",
          join(dir, "src/agent.ts:target"),
        ],
        {
          cwd: dir,
          env: {
            PATH: process.env.PATH,
            FI_BASE_URL: apiUrl,
            FI_API_KEY: "k",
            FI_SECRET_KEY: "s",
          },
          timeout: 10000,
        },
      );
      expect(res.stdout).toContain(SKIP);
      expect(() => readFileSync(logFile, "utf8")).toThrow();
    } finally {
      await new Promise((done) => server.close(done));
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
