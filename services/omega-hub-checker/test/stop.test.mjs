/**
 * The worker as an operator runs it, with its health port open: told to stop, or done with its one
 * round, it ends and gives the port free. A stand-in registry never has work, and a fake `docker` on
 * PATH answers for the runner image.
 */
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { JUDGE_LABEL } from "../src/judge.mjs";

const MAIN = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../src/main.mjs");
const dir = mkdtempSync(path.join(tmpdir(), "ohc-stop-"));
const registry = createServer((_request, response) => response.writeHead(204).end());
const workers = [];

before(async () => {
  writeFileSync(path.join(dir, "docker"), `#!/bin/sh\nif [ "$1" = image ]; then echo "sha256:abc 0123456789 ${JUDGE_LABEL}"; fi\n`);
  chmodSync(path.join(dir, "docker"), 0o755);
  registry.listen(0, "127.0.0.1");
  await once(registry, "listening");
});
after(() => {
  for (const worker of workers) worker.kill("SIGKILL");
  registry.close();
  registry.closeAllConnections();
  rmSync(dir, { recursive: true, force: true });
});

async function freePort() {
  const server = createServer().listen(0, "127.0.0.1");
  await once(server, "listening");
  const { port } = server.address();
  server.close();
  await once(server, "close");
  return port;
}

function start(port, ...args) {
  const worker = spawn(process.execPath, [MAIN, ...args], {
    stdio: "ignore",
    env: {
      PATH: `${dir}:/usr/bin:/bin`,
      OMEGA_HUB_URL: `http://127.0.0.1:${registry.address().port}`,
      OMEGA_HUB_CHECKER_TOKEN: "test-only",
      OMEGA_HUB_RUNNER_IMAGE: "runner:test",
      OMEGA_HUB_POLL_MS: "100",
      OMEGA_HUB_CHECKER_HEALTH_PORT: String(port),
    },
  });
  workers.push(worker);
  return worker;
}

/** How the worker ended, or "still running" after `ms`. */
const ended = (worker, ms = 10_000) =>
  Promise.race([
    once(worker, "exit").then(([code, signal]) => signal ?? code),
    new Promise((resolve) => setTimeout(() => resolve("still running"), ms).unref()),
  ]);

async function answers(port) {
  for (let tries = 0; tries < 100; tries += 1) {
    const response = await fetch(`http://127.0.0.1:${port}/healthz`).catch(() => null);
    if (response) return response.status;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  return null;
}

for (const signal of ["SIGTERM", "SIGINT"]) {
  test(`${signal} ends a waiting worker, and the next one gets its health port`, async () => {
    const port = await freePort();
    const first = start(port);
    assert.equal(await answers(port), 200);
    first.kill(signal);
    assert.equal(await ended(first), 0);
    const second = start(port);
    assert.equal(await answers(port), 200);
    assert.equal(second.exitCode, null);
    second.kill(signal);
    assert.equal(await ended(second), 0);
  });
}

test("one round ends by itself with the health port open", async () => {
  assert.equal(await ended(start(await freePort(), "--once")), 0);
});
