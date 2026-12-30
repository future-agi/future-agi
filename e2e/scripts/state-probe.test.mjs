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
const { StateProbe, spanAttributes, typedAttribute, mirroredTime } =
  await import("../lib/state-probe.ts");

const source = "http://localhost:24320";
// Pool connects lazily; these tests never open a database connection.
const newProbe = (t) => {
  const probe = new StateProbe({
    api: {},
    tdbUrl: source,
    tdbDatabase: "source_db",
    tdbApiKey: "attached-key",
    pgUrl: "postgresql://unused:unused@localhost:1/unused",
  });
  t.after(() => probe.dispose());
  return probe;
};

test("probe binds parameters and sends the key as a bearer token", async (t) => {
  const probe = newProbe(t);
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url: new URL(url), init });
    return new Response('{"value_json":"7"}\n{"value_json":"8"}\n');
  });
  const sql =
    "SELECT value_json FROM fi_observed_attribute_values WHERE project_id={p:String} LIMIT {n:UInt8}";
  assert.deepEqual(await probe.tdb(sql, { p: "project & unicode 日本", n: 2 }), [
    { value_json: "7" },
    { value_json: "8" },
  ]);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url.origin, source);
  assert.deepEqual(Object.fromEntries(calls[0].url.searchParams), {
    database: "source_db",
    default_format: "JSONEachRow",
    param_p: "project & unicode 日本",
    param_n: "2",
  });
  assert.deepEqual(calls[0].init, {
    method: "POST",
    body: sql,
    headers: { Authorization: "Bearer attached-key", connection: "close" },
  });
});

test("probe reads an empty answer as no rows and reports a refusal", async (t) => {
  const probe = newProbe(t);
  t.mock.method(globalThis, "fetch", async () => new Response("\n"));
  assert.deepEqual(await probe.tdb("SELECT id FROM spans"), []);
  t.mock.method(
    globalThis,
    "fetch",
    async () => new Response("Code: 60. DB::Exception: Not found", { status: 404 }),
  );
  await assert.rejects(
    probe.tdb("SELECT id FROM nosuch"),
    /^Error: TrajectDB 404: Code: 60\. DB::Exception: Not found$/,
  );
});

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
    const probe = newProbe(t);
    const queued = [...failures];
    const calls = [];
    t.mock.method(globalThis, "fetch", async (url, init) => {
      calls.push(init);
      const code = queued.shift();
      if (code) throw fetchFailed(code);
      return new Response('{"id":"1"}\n');
    });
    const read = probe.tdb("SELECT id FROM spans");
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

test("span attributes are split by type, without the span's own columns", () => {
  const attributes = {
    city: "Pune",
    n: 7,
    score: 4.5,
    paid: false,
    empty: "",
    missing: null,
    // TrajectDB repeats these stored columns among the attributes.
    project_id: "p",
    observation_type: "llm",
    _version: 5,
    is_deleted: false,
    attributes_extra: "{}",
  };
  assert.deepEqual(spanAttributes(attributes), {
    attrs_string: { city: "Pune", empty: "" },
    attrs_number: { n: 7, score: 4.5 },
    attrs_bool: { paid: false },
  });
  assert.deepEqual(spanAttributes(null), {
    attrs_string: {},
    attrs_number: {},
    attrs_bool: {},
  });
  const none = { string: "", has_string: 0, number: 0, has_number: 0, bool: 0, has_bool: 0 };
  assert.deepEqual(typedAttribute(attributes, "n"), { ...none, number: 7, has_number: 1 });
  assert.deepEqual(typedAttribute(attributes, "paid"), { ...none, has_bool: 1 });
  assert.deepEqual(typedAttribute(attributes, "empty"), { ...none, has_string: 1 });
  assert.deepEqual(typedAttribute(attributes, "nosuch"), none);
});

test("a mirrored Postgres time is read with microseconds, in UTC only", () => {
  for (const [text, iso] of [
    ["2026-12-30 05:52:00.66+00", "2026-12-30T05:52:00.660000Z"],
    ["2026-12-30 05:52:00.123456+00", "2026-12-30T05:52:00.123456Z"],
    ["2026-12-30 05:52:00+00:00", "2026-12-30T05:52:00.000000Z"],
    [null, null],
  ])
    assert.equal(mirroredTime(text), iso);
  for (const text of ["2026-12-30 05:52:00+05:30", "2026-12-30 05:52:00", ""])
    assert.throws(() => mirroredTime(text), /Not a mirrored UTC timestamp/);
});

const keys = [
  "E2E_TRAJECTDB_URL",
  "E2E_TRAJECTDB_DB",
  "E2E_TRAJECTDB_API_KEY",
  "TRAJECTDB_API_KEY",
];
for (const [index, [name, overrides, url, db, key]] of [
  ["managed defaults", {}, "http://localhost:24318", "default", ""],
  [
    "takes the key bin/e2e exports for the stack",
    { TRAJECTDB_API_KEY: "stack-key" },
    "http://localhost:24318",
    "default",
    "stack-key",
  ],
  [
    "takes an attached TrajectDB and its key",
    {
      E2E_TRAJECTDB_URL: source,
      E2E_TRAJECTDB_DB: "source_db",
      E2E_TRAJECTDB_API_KEY: "attached-key",
      TRAJECTDB_API_KEY: "stack-key",
    },
    source,
    "source_db",
    "attached-key",
  ],
].entries()) {
  test(`env ${name}`, async (t) => {
    const before = Object.fromEntries(
      keys.map((name) => [name, process.env[name]]),
    );
    t.after(() => {
      for (const name of keys) {
        if (before[name] === undefined) delete process.env[name];
        else process.env[name] = before[name];
      }
    });
    for (const name of keys) delete process.env[name];
    Object.assign(process.env, overrides);
    const { E2E } = await import(`../lib/env.ts?case=${index}`);
    assert.equal(E2E.tdbUrl, url);
    assert.equal(E2E.tdbDatabase, db);
    assert.equal(E2E.tdbApiKey, key);
    // The collector's OTLP/HTTP port, beside TrajectDB's on the host.
    assert.equal(E2E.collectorUrl, process.env.E2E_COLLECTOR_URL ?? "http://localhost:24328");
  });
}

// bin/e2e makes a key per stack. A key written here would be a published one.
for (const file of ["e2e.env", "standalone-e2e.env", "error-feed-e2e.env"]) {
  test(`${file} holds no TrajectDB key`, () => {
    const lines = readFileSync(new URL(`../stack/${file}`, import.meta.url), "utf8")
      .split("\n");
    assert.deepEqual(
      lines.filter((line) => /^[A-Z_]*TRAJECTDB_(?:[A-Z]+_)?(?:API_KEY|SECRET)=./.test(line)),
      [],
    );
  });
}
