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
const { StateProbe } = await import("../lib/state-probe.ts");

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
        Connection: "close",
      },
    });
    assert.deepEqual(calls[1].init.headers, calls[0].init.headers);
    assert.equal(calls[1].url.origin, source);
    assert.equal(calls[1].url.searchParams.get("database"), "source_db");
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
    const lines = readFileSync(new URL(`../stack/${file}`, import.meta.url), "utf8")
      .split("\n");
    assert.deepEqual(
      lines.filter((line) => line.startsWith("CH_PASSWORD=")),
      ["CH_PASSWORD=e2e-clickhouse-password"],
    );
  });
}

// ClickHouse closes a keep-alive connection once it has been idle for its keep-alive timeout.
// A worker blocked in a synchronous step (seedEnvironment's docker exec) can send its next
// query on such a connection just as ClickHouse closes it: "fetch failed: other side closed".
// This server closes a used connection the moment a second query arrives on it, so a probe
// that reuses connections fails here every time, not once in many runs.
test("a query never goes out on a connection ClickHouse may be closing", async (t) => {
  const { createServer } = await import("node:http");
  const { once } = await import("node:events");
  const used = new WeakSet();
  const server = createServer((req, res) => {
    if (used.has(req.socket)) {
      req.socket.destroy();
      return;
    }
    used.add(req.socket);
    req.resume();
    req.on("end", () => res.end('{"n":1}\n'));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => server.close());
  const probe = new StateProbe({
    api: {},
    chUrl: `http://127.0.0.1:${server.address().port}`,
    chDatabase: "default",
    chPassword: "attached-password",
    pgUrl: "postgresql://unused:unused@localhost:1/unused",
  });
  t.after(() => probe.dispose());
  for (let query = 0; query < 4; query++) {
    assert.deepEqual(await probe.ch("SELECT 1 AS n"), [{ n: 1 }]);
  }
});
