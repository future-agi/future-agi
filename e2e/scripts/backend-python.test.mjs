import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import ts from "typescript";

const lib = new URL("../lib/", import.meta.url).href;
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(lib) && /^\.\.?\/[^.]+$/.test(specifier))
      return nextResolve(`${specifier}.ts`, context);
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    const loaded = nextLoad(url, context);
    if (!url.startsWith(lib) || !url.endsWith(".ts")) return loaded;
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

const { runBackendPython, runBackendPythonJson, resetWarmExecCacheForTest } =
  await import("../lib/backend-python.ts");

// Run the fake HTTP server in a child process because runBackendPython uses
// synchronous curl (which blocks the caller's event loop, unlike the separate
// backend container in real E2E runs).
async function startMockServer(t, responses) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "mock-warm-http-"));
  const logFile = path.join(dir, "requests.jsonl");
  writeFileSync(logFile, "");
  const serverScript = `
const fs = require("node:fs");
const http = require("node:http");
const responses = ${JSON.stringify(responses)};
let idx = 0;
const srv = http.createServer((req, res) => {
  const chunks = [];
  req.on("data", (c) => chunks.push(c));
  req.on("end", () => {
    const raw = Buffer.concat(chunks).toString("utf8");
    fs.appendFileSync(${JSON.stringify(logFile)}, JSON.stringify({
      method: req.method,
      url: req.url,
      body: raw ? JSON.parse(raw) : null,
    }) + "\\n");
    const reply = responses[Math.min(idx++, responses.length - 1)];
    res.writeHead(reply.status, { "Content-Type": "application/json" });
    res.end(typeof reply.body === "string" ? reply.body : JSON.stringify(reply.body));
  });
});
srv.listen(0, "127.0.0.1", () => {
  process.stdout.write(String(srv.address().port) + "\\n");
});
`;
  const child = spawn(process.execPath, ["-e", serverScript], {
    stdio: ["ignore", "pipe", "pipe"],
  });
  const port = await new Promise((resolve, reject) => {
    let buf = "";
    child.stdout.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      if (buf.includes("\n")) resolve(Number(buf.trim()));
    });
    child.on("error", reject);
    child.on("exit", (code) => reject(new Error(`mock server exited ${code}`)));
  });
  t.after(() => {
    child.kill("SIGTERM");
    rmSync(dir, { recursive: true, force: true });
  });
  return {
    url: `http://127.0.0.1:${port}`,
    readRequests: () =>
      readFileSync(logFile, "utf8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((line) => JSON.parse(line)),
  };
}

function makeFakeDockerBin(t) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "fake-docker-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const logFile = path.join(dir, "docker.jsonl");
  writeFileSync(logFile, "");
  const script = `#!/usr/bin/env node
const fs = require("node:fs");
const args = process.argv.slice(2);
fs.appendFileSync(${JSON.stringify(logFile)}, JSON.stringify(args) + "\\n");
if (args[0] === "cp") process.exit(0);
if (args[0] === "exec") {
  process.stdout.write(JSON.stringify({ via_fake_docker: true, args }) + "\\n");
  process.exit(0);
}
process.exit(1);
`;
  const dockerBin = path.join(dir, "docker");
  writeFileSync(dockerBin, script);
  chmodSync(dockerBin, 0o755);
  return {
    dir,
    readCalls: () =>
      readFileSync(logFile, "utf8")
        .trim()
        .split("\n")
        .filter(Boolean)
        .map((line) => JSON.parse(line)),
  };
}

test("warm-exec POSTs payload to /e2e/warm-exec/ and parses JSON output", async (t) => {
  resetWarmExecCacheForTest();
  const srv = await startMockServer(t, [
    {
      status: 200,
      body: {
        exit_code: 0,
        stdout: 'noise line\n{"ok":true,"n":42}\n',
        stderr: "",
        timed_out: false,
      },
    },
  ]);

  const out = runBackendPythonJson({
    code: "print('hi')",
    filename: "/tmp/unit.py",
    argv: ["--x"],
    env: { SEED_ORG_ID: "org-1" },
    stdin: "hello",
    apiUrl: srv.url,
  });
  assert.deepEqual(out, { ok: true, n: 42 });
  const seen = srv.readRequests();
  assert.equal(seen.length, 1);
  assert.equal(seen[0].method, "POST");
  assert.equal(seen[0].url, "/e2e/warm-exec/");
  assert.equal(seen[0].body.code, "print('hi')");
  assert.equal(seen[0].body.filename, "/tmp/unit.py");
  assert.deepEqual(seen[0].body.argv, ["--x"]);
  assert.deepEqual(seen[0].body.env, { SEED_ORG_ID: "org-1" });
  assert.equal(seen[0].body.stdin, "hello");
});

test("warm-exec non-zero script exit throws without falling back to docker exec", async (t) => {
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    {
      status: 200,
      body: {
        exit_code: 1,
        stdout: "",
        stderr: "ValueError: bad org\n",
        timed_out: false,
      },
    },
  ]);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  assert.throws(
    () =>
      runBackendPython({
        code: "raise ValueError('bad org')",
        container: "fake-backend",
        apiUrl: srv.url,
      }),
    /exited with status 1[\s\S]*ValueError: bad org/,
  );
  assert.equal(fake.readCalls().length, 0);
});

test("404 falls back to docker exec with E2E_DISABLE_DB_POOL=1 and caches unavailability", async (t) => {
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    { status: 404, body: { detail: "Not found" } },
  ]);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  const r1 = runBackendPython({
    code: "print(1)",
    container: "standalone-app",
    env: { FOO: "bar" },
    apiUrl: srv.url,
  });
  assert.equal(r1.via, "docker-exec");
  assert.equal(srv.readRequests().length, 1);

  const calls = fake.readCalls();
  assert.equal(calls.length, 2); // docker cp + docker exec
  assert.equal(calls[0][0], "cp");
  assert.equal(calls[1][0], "exec");
  assert.ok(calls[1].includes("E2E_DISABLE_DB_POOL=1"));
  assert.ok(calls[1].includes("FOO=bar"));

  // Second call for the same 404 apiUrl skips the HTTP probe completely.
  const r2 = runBackendPython({
    code: "print(2)",
    container: "standalone-app",
    apiUrl: srv.url,
  });
  assert.equal(r2.via, "docker-exec");
  assert.equal(srv.readRequests().length, 1);
});

test("E2E_WARM_EXEC=0 bypasses HTTP warm-exec completely", async (t) => {
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    { status: 200, body: { exit_code: 0, stdout: "warm", stderr: "" } },
  ]);

  const prevPath = process.env.PATH;
  const prevFlag = process.env.E2E_WARM_EXEC;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  process.env.E2E_WARM_EXEC = "0";
  t.after(() => {
    process.env.PATH = prevPath;
    if (prevFlag === undefined) delete process.env.E2E_WARM_EXEC;
    else process.env.E2E_WARM_EXEC = prevFlag;
  });

  const res = runBackendPython({
    code: "print(1)",
    container: "explicit-backend",
    apiUrl: srv.url,
  });
  assert.equal(res.via, "docker-exec");
  assert.equal(srv.readRequests().length, 0);
});

test("503 fails open to docker exec without permanently caching unavailability", async (t) => {
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    { status: 503, body: { error: "starting" } },
    { status: 200, body: { exit_code: 0, stdout: "recovered\n", stderr: "" } },
  ]);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  const r1 = runBackendPython({ code: "print(1)", container: "c", apiUrl: srv.url });
  assert.equal(r1.via, "docker-exec");
  const r2 = runBackendPython({ code: "print(2)", container: "c", apiUrl: srv.url });
  assert.equal(r2.via, "warm-exec");
  assert.equal(r2.stdout, "recovered\n");
  assert.equal(srv.readRequests().length, 2);
});
