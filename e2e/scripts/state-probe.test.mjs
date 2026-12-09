import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import test from "node:test";
import ts from "typescript";

// Use E2E's existing compiler for parameter properties unsupported by Node's
// strip-only TS loader. Import the real modules/pg.Pool; mock only HTTP below.
const modules = ["../lib/state-probe.ts", "../lib/env.ts"].map(
  (p) => new URL(p, import.meta.url).href,
);
registerHooks({
  load(url, context, nextLoad) {
    const loaded = nextLoad(url, context);
    if (!modules.includes(url.split("?")[0])) return loaded;
    return {
      ...loaded,
      format: "module",
      source: ts.transpileModule(String(loaded.source), {
        compilerOptions: {
          target: ts.ScriptTarget.ES2022,
          module: ts.ModuleKind.ESNext,
        },
      }).outputText,
    };
  },
});
const { StateProbe, POLL } = await import("../lib/state-probe.ts");

// Every budget, pinned: a flow names its wait by what it waits on (README
// "The three assertion lanes"), so a silent change here moves every flow.
test("POLL budgets are pinned, each to what it waits on", () => {
  assert.deepEqual(POLL, {
    SPAN_VISIBLE: { timeout: 15_000, intervals: [500, 1000, 2000] },
    EVAL_RESULT: { timeout: 90_000, intervals: [2000, 5000] },
    CDC_VISIBLE: { timeout: 180_000, intervals: [2000, 5000] },
    ASYNC_JOB: { timeout: 60_000, intervals: [2000, 5000] },
    // AGENTCC_SYNC_INTERVAL (60 s, both stacks) + 15 s.
    GATEWAY_SYNC: { timeout: 75_000, intervals: [2000, 5000] },
    // A 30-60 s schedule interval after a 30 s retry backoff, plus the run.
    SCHEDULE_TICK: { timeout: 150_000, intervals: [2000, 5000] },
  });
  // The sync budget must outlast the gateway's sync interval in both stacks.
  for (const file of ["e2e.env", "standalone-e2e.env"]) {
    const text = readFileSync(
      new URL(`../stack/${file}`, import.meta.url),
      "utf8",
    );
    assert.doesNotMatch(
      text,
      /^AGENTCC_SYNC_INTERVAL=/m,
      `${file} must keep the 60s default`,
    );
  }
  for (const file of ["docker-compose.yml", "docker-compose.distributed.yml"]) {
    const text = readFileSync(
      new URL(`../../${file}`, import.meta.url),
      "utf8",
    );
    assert.match(
      text,
      /^ +AGENTCC_SYNC_INTERVAL: \$\{AGENTCC_SYNC_INTERVAL:-60s\}$/m,
      file,
    );
  }
});

const source = "http://localhost:28125";
const catalog = "http://localhost:28123";
const database = "attached_catalog";
for (const [name, options, expectedHost, expectedDatabase] of [
  [
    "defaults to source host and property_catalog",
    {},
    source,
    "property_catalog",
  ],
  [
    "routes catalog separately without changing source",
    { catalogChUrl: catalog, catalogChDatabase: database },
    catalog,
    database,
  ],
]) {
  test(`probe ${name}`, async (t) => {
    // Pool connects lazily; this test never opens a database connection.
    const probe = new StateProbe({
      api: {},
      chUrl: source,
      chDatabase: "source_db",
      chPassword: "attached-password",
      pgUrl: "postgresql://unused:unused@localhost:1/unused",
      ...options,
    });
    t.after(() => probe.dispose());
    const calls = [];
    t.mock.method(globalThis, "fetch", async (url, init) => {
      calls.push({ url: new URL(url), init });
      return new Response('{"value_json":"7"}\n');
    });
    const sql =
      "SELECT value_json FROM observed_attribute_values WHERE project_id={p:String}";
    assert.deepEqual(
      await probe.catalogCh(sql, { p: "project & unicode 日本" }),
      [{ value_json: "7" }],
    );
    await probe.ch("SELECT id FROM spans");
    assert.equal(calls[0].url.origin, expectedHost);
    assert.equal(calls[0].url.searchParams.get("database"), expectedDatabase);
    assert.equal(
      calls[0].url.searchParams.get("default_format"),
      "JSONEachRow",
    );
    assert.equal(
      calls[0].url.searchParams.get("param_p"),
      "project & unicode 日本",
    );
    assert.deepEqual(calls[0].init, {
      method: "POST",
      body: sql,
      headers: {
        "X-ClickHouse-User": "default",
        "X-ClickHouse-Key": "attached-password",
        connection: "close",
      },
    });
    assert.deepEqual(calls[1].init.headers, calls[0].init.headers);
    assert.equal(calls[1].url.origin, source);
    assert.equal(calls[1].url.searchParams.get("database"), "source_db");
  });
}

// fetch's own shape for a failed request: TypeError("fetch failed", { cause }).
const fetchFailed = (code) =>
  new TypeError("fetch failed", {
    cause: Object.assign(new Error("other side closed"), { code }),
  });

for (const [name, failures, outcome] of [
  ["retries a read once when the socket closed under it", ["UND_ERR_SOCKET"], 2],
  ["retries a read once after a connection reset", ["ECONNRESET"], 2],
  [
    "gives up after the one retry",
    ["UND_ERR_SOCKET", "UND_ERR_SOCKET"],
    "UND_ERR_SOCKET",
  ],
  ["does not retry a refused connection", ["ECONNREFUSED"], "ECONNREFUSED"],
]) {
  test(`probe ${name}`, async (t) => {
    const probe = new StateProbe({
      api: {},
      chUrl: source,
      chDatabase: "source_db",
      chPassword: "attached-password",
      pgUrl: "postgresql://unused:unused@localhost:1/unused",
    });
    t.after(() => probe.dispose());
    const queued = [...failures];
    const calls = [];
    t.mock.method(globalThis, "fetch", async (url, init) => {
      calls.push(init);
      const code = queued.shift();
      if (code) throw fetchFailed(code);
      return new Response('{"id":"1"}\n');
    });
    const read = probe.ch("SELECT id FROM spans");
    if (typeof outcome === "number") {
      assert.deepEqual(await read, [{ id: "1" }]);
      assert.equal(calls.length, outcome);
      assert.deepEqual(calls[1], calls[0]);
    } else {
      await assert.rejects(read, (err) => err.cause?.code === outcome);
      assert.equal(calls.length, outcome === "ECONNREFUSED" ? 1 : 2);
    }
  });
}

const keys = [
  "E2E_CH_URL",
  "E2E_CH_DB",
  "E2E_CATALOG_CH_URL",
  "E2E_CATALOG_CH_DB",
  "E2E_CH_PASSWORD",
];
for (const [index, [name, overrides, host, db]] of [
  ["managed defaults", {}, "http://localhost:28123", "property_catalog"],
  [
    "inherits only the source host",
    { E2E_CH_URL: source, E2E_CH_DB: "source_db" },
    source,
    "property_catalog",
  ],
  [
    "explicit catalog overrides",
    {
      E2E_CH_URL: source,
      E2E_CH_DB: "source_db",
      E2E_CATALOG_CH_URL: catalog,
      E2E_CATALOG_CH_DB: database,
    },
    catalog,
    database,
  ],
].entries()) {
  test(`env ${name}`, async (t) => {
    const before = Object.fromEntries(
      keys.map((key) => [key, process.env[key]]),
    );
    t.after(() => {
      for (const key of keys) {
        if (before[key] === undefined) delete process.env[key];
        else process.env[key] = before[key];
      }
    });
    for (const key of keys) delete process.env[key];
    Object.assign(process.env, overrides);
    const { E2E } = await import(`../lib/env.ts?case=${index}`);
    assert.equal(E2E.catalogChUrl, host);
    assert.equal(E2E.catalogChDatabase, db);
    assert.equal(E2E.chUrl, overrides.E2E_CH_URL ?? "http://localhost:28123");
    assert.equal(E2E.chDatabase, overrides.E2E_CH_DB ?? "default");
    assert.equal(E2E.chPassword, "e2e-clickhouse-password");
  });
}

test("env takes the ClickHouse password of an attached stack", async (t) => {
  const before = process.env.E2E_CH_PASSWORD;
  t.after(() => {
    if (before === undefined) delete process.env.E2E_CH_PASSWORD;
    else process.env.E2E_CH_PASSWORD = before;
  });
  process.env.E2E_CH_PASSWORD = "";
  const { E2E } = await import("../lib/env.ts?case=password");
  assert.equal(E2E.chPassword, "");
});

// Both managed stacks run ClickHouse with the password the probe sends.
for (const file of ["e2e.env", "standalone-e2e.env"]) {
  test(`${file} gives ClickHouse the probe's password`, () => {
    const lines = readFileSync(
      new URL(`../stack/${file}`, import.meta.url),
      "utf8",
    ).split("\n");
    assert.deepEqual(
      lines.filter((line) => line.startsWith("CH_PASSWORD=")),
      ["CH_PASSWORD=e2e-clickhouse-password"],
    );
  });
}
