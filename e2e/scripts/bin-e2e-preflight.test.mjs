// bin/e2e build and up before the first boot, against a stand-in `docker` on
// PATH that records every call (no Docker daemon is used).
// Run with: node --test e2e/scripts/bin-e2e-preflight.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  chmodSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../..",
);
const binE2e = path.join(root, "bin", "e2e");
const executorBase = readFileSync(
  path.join(root, "futureagi/code-executor/Dockerfile"),
  "utf8",
).match(/^ARG CODE_EXECUTOR_BASE=(\S+)/m)[1];

// One line per call: COMPOSE_BAKE as the call saw it, then the arguments.
const fakeDocker = `#!/usr/bin/env bash
printf '%s|%s\\n' "\${COMPOSE_BAKE-<unset>}" "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  buildx) exit "\${FAKE_BUILDX_RC:-0}" ;;
  image|manifest) exit 1 ;;
  compose) for a in "$@"; do [[ "$a" == up ]] && exit 3; done; exit 0 ;;
esac
exit 0
`;

function run(args, env = {}) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "bin-e2e-preflight-"));
  try {
    writeFileSync(path.join(dir, "docker"), fakeDocker);
    chmodSync(path.join(dir, "docker"), 0o755);
    const log = path.join(dir, "docker.log");
    writeFileSync(log, "");
    const childEnv = {
      ...process.env,
      PATH: `${dir}:${process.env.PATH}`,
      HOME: dir,
      XDG_CACHE_HOME: path.join(dir, "cache"),
      FAKE_DOCKER_LOG: log,
      ...env,
    };
    for (const key of ["COMPOSE_BAKE", "DOCKER_BUILDKIT", "E2E_STACK"])
      if (!(key in env)) delete childEnv[key];
    const result = spawnSync("bash", [binE2e, ...args], {
      cwd: root,
      env: childEnv,
      encoding: "utf8",
      timeout: 60_000,
    });
    const calls = readFileSync(log, "utf8").split("\n").filter(Boolean);
    return { ...result, calls };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const builds = (calls) =>
  calls.map((c) => c.split("|")[1]).filter((c) => c.startsWith("build "));

test("build without buildx stops before building and prints the exact fix", () => {
  const r = run(["build", "frontend"], { FAKE_BUILDX_RC: "1" });
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /buildx/);
  assert.match(r.stderr, /FROM --platform=\$BUILDPLATFORM/);
  assert.match(r.stderr, /docker-buildx-plugin/);
  assert.match(r.stderr, /~\/\.docker\/cli-plugins\/docker-buildx/);
  assert.match(r.stderr, /docker buildx version/);
  assert.deepEqual(builds(r.calls), []);
});

test("build with DOCKER_BUILDKIT=0 names the setting that selects the classic builder", () => {
  const r = run(["build", "standalone"], { DOCKER_BUILDKIT: "0" });
  assert.notEqual(r.status, 0);
  assert.match(r.stderr, /DOCKER_BUILDKIT=0/);
  assert.match(r.stderr, /unset DOCKER_BUILDKIT/);
  assert.deepEqual(builds(r.calls), []);
});

test("build executor first builds the pinned base image when it is missing", () => {
  const r = run(["build", "executor"]);
  assert.equal(r.status, 0, r.stderr);
  const b = builds(r.calls);
  assert.equal(b.length, 2, b.join("\n"));
  assert.match(b[0], new RegExp(`-t ${executorBase} `));
  assert.match(
    b[0],
    /-f futureagi\/code-executor\/Dockerfile\.base futureagi\/code-executor$/,
  );
  assert.match(b[1], /-t futureagi\/code-executor:e2e-local /);
});

test("build standalone builds the executor base before the executor", () => {
  const r = run(["build", "standalone"]);
  assert.equal(r.status, 0, r.stderr);
  const b = builds(r.calls);
  const base = b.findIndex((c) => c.includes(`-t ${executorBase} `));
  const executor = b.findIndex((c) =>
    c.includes("-t futureagi/code-executor:"),
  );
  assert.ok(base >= 0, `no ${executorBase} build:\n${b.join("\n")}`);
  assert.ok(base < executor, b.join("\n"));
});

test("up runs Compose with COMPOSE_BAKE=false and prints that command", () => {
  const r = run(["up"], { E2E_STACK: "standalone" });
  assert.equal(r.status, 3, r.stderr);
  const up = r.calls.find((c) => / up -d --wait /.test(c));
  assert.ok(up, r.calls.join("\n"));
  assert.equal(up.split("|")[0], "false");
  assert.match(
    r.stdout,
    /^Running: COMPOSE_BAKE=false docker compose .* up -d --wait /m,
  );
});

test("up keeps a COMPOSE_BAKE the caller set", () => {
  const r = run(["up"], { E2E_STACK: "standalone", COMPOSE_BAKE: "true" });
  const up = r.calls.find((c) => / up -d --wait /.test(c));
  assert.ok(up, r.calls.join("\n"));
  assert.equal(up.split("|")[0], "true");
  assert.match(r.stdout, /^Running: COMPOSE_BAKE=true docker compose /m);
});
