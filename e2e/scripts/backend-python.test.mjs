import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { registerHooks } from "node:module";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import ts from "typescript";

process.env.E2E_PG_URL = "postgresql://futureagi:futureagi@localhost:25432/futureagi";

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

function clearWarmEnv(t) {
  const prevWarm = process.env.E2E_WARM_EXEC;
  const prevContainer = process.env.SIMULATE_SEED_CONTAINER;
  delete process.env.E2E_WARM_EXEC;
  delete process.env.SIMULATE_SEED_CONTAINER;
  t.after(() => {
    if (prevWarm === undefined) delete process.env.E2E_WARM_EXEC;
    else process.env.E2E_WARM_EXEC = prevWarm;
    if (prevContainer === undefined) delete process.env.SIMULATE_SEED_CONTAINER;
    else process.env.SIMULATE_SEED_CONTAINER = prevContainer;
  });
}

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
if (args[0] === "ps") {
  process.stdout.write(
    "fake-pg\\t0.0.0.0:25432->5432/tcp\\tfake-proj\\tpostgres\\n" +
    "fake-backend\\t0.0.0.0:8100->8000/tcp\\tfake-proj\\tbackend\\n"
  );
  process.exit(0);
}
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

function makeFakeCurlBin(t, exitCode) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "fake-curl-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const logFile = path.join(dir, "curl.jsonl");
  writeFileSync(logFile, "");
  const script = `#!/usr/bin/env node
const fs = require("node:fs");
fs.appendFileSync(${JSON.stringify(logFile)}, JSON.stringify(process.argv.slice(2)) + "\\n");
process.stderr.write("fake curl exit ${exitCode}\\n");
process.exit(${exitCode});
`;
  const curlBin = path.join(dir, "curl");
  writeFileSync(curlBin, script);
  chmodSync(curlBin, 0o755);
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

async function getUnusedPort() {
  return await new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

test("warm-exec POSTs payload to /e2e/warm-exec/ and parses JSON output", async (t) => {
  clearWarmEnv(t);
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
  clearWarmEnv(t);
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
        apiUrl: srv.url,
      }),
    /exited with status 1[\s\S]*ValueError: bad org/,
  );
  assert.equal(fake.readCalls().length, 0);
});

test("404 falls back to docker exec with E2E_DISABLE_DB_POOL=1 and caches unavailability", async (t) => {
  clearWarmEnv(t);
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
    env: { FOO: "bar" },
    apiUrl: srv.url,
  });
  assert.equal(r1.via, "docker-exec");
  assert.equal(srv.readRequests().length, 1);

  const calls = fake.readCalls();
  assert.equal(calls.length, 3); // docker ps + docker cp + docker exec
  assert.equal(calls[0][0], "ps");
  assert.equal(calls[1][0], "cp");
  assert.equal(calls[2][0], "exec");
  assert.ok(calls[2].includes("E2E_DISABLE_DB_POOL=1"));
  assert.ok(calls[2].includes("FOO=bar"));
  assert.ok(calls[2].includes("fake-backend"));

  // Second call for the same 404 apiUrl skips the HTTP probe completely.
  const r2 = runBackendPython({
    code: "print(2)",
    apiUrl: srv.url,
  });
  assert.equal(r2.via, "docker-exec");
  assert.equal(srv.readRequests().length, 1);
});

test("curl exit 7 (CURLE_COULDNT_CONNECT) falls back to docker exec", async (t) => {
  clearWarmEnv(t);
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const closedPort = await getUnusedPort();

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  const res = runBackendPython({
    code: "print(1)",
    apiUrl: `http://127.0.0.1:${closedPort}`,
  });
  assert.equal(res.via, "docker-exec");
  assert.ok(fake.readCalls().some((args) => args[0] === "exec"));
});

test("HTTP 503 throws without falling back to docker exec", async (t) => {
  clearWarmEnv(t);
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    { status: 503, body: { error: "daemon unavailable" } },
  ]);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  assert.throws(
    () => runBackendPython({ code: "print(1)", apiUrl: srv.url }),
    /warm-exec returned HTTP 503/,
  );
  assert.equal(srv.readRequests().length, 1);
  assert.equal(fake.readCalls().length, 0);
});

test("curl exit 28 (timeout) throws without falling back to docker exec", async (t) => {
  clearWarmEnv(t);
  resetWarmExecCacheForTest();
  const fakeDocker = makeFakeDockerBin(t);
  const fakeCurl = makeFakeCurlBin(t, 28);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fakeCurl.dir}:${fakeDocker.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  assert.throws(
    () =>
      runBackendPython({
        code: "print(1)",
        timeoutMs: 240_000,
        apiUrl: "http://127.0.0.1:18100",
      }),
    /warm-exec transport failed/,
  );
  assert.equal(fakeDocker.readCalls().length, 0);
  const curlCalls = fakeCurl.readCalls();
  assert.equal(curlCalls.length, 1);
  // --max-time must be ceil(240) + 60 = 300 (> START_TIMEOUT_S + io_timeout).
  const maxTimeIdx = curlCalls[0].indexOf("--max-time");
  assert.ok(maxTimeIdx >= 0);
  assert.equal(curlCalls[0][maxTimeIdx + 1], "300");
});

test("explicit opts.container bypasses HTTP warm-exec and targets that container", async (t) => {
  clearWarmEnv(t);
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    { status: 200, body: { exit_code: 0, stdout: "warm", stderr: "" } },
  ]);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  t.after(() => {
    process.env.PATH = prevPath;
  });

  const res = runBackendPython({
    code: "print(1)",
    container: "explicit-backend",
    apiUrl: srv.url,
  });
  assert.equal(res.via, "docker-exec");
  assert.equal(srv.readRequests().length, 0);
  const calls = fake.readCalls();
  assert.equal(calls.length, 2); // cp + exec (no docker ps needed)
  assert.ok(calls[1].includes("explicit-backend"));
});

test("E2E_WARM_EXEC=0 bypasses HTTP warm-exec completely", async (t) => {
  clearWarmEnv(t);
  resetWarmExecCacheForTest();
  const fake = makeFakeDockerBin(t);
  const srv = await startMockServer(t, [
    { status: 200, body: { exit_code: 0, stdout: "warm", stderr: "" } },
  ]);

  const prevPath = process.env.PATH;
  process.env.PATH = `${fake.dir}:${prevPath}`;
  process.env.E2E_WARM_EXEC = "0";
  t.after(() => {
    process.env.PATH = prevPath;
  });

  const res = runBackendPython({
    code: "print(1)",
    apiUrl: srv.url,
  });
  assert.equal(res.via, "docker-exec");
  assert.equal(srv.readRequests().length, 0);
});
