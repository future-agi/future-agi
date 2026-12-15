import test from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { hostname, tmpdir } from "node:os";
import path from "node:path";
import { gzipSync } from "node:zlib";
import { isSafeRedactPattern } from "../vendor/omega-hub/src/manifest.mjs";
import { redactText } from "../vendor/omega-hub/src/cast.mjs";
import { CHECKER_LABEL, InfraError, OWNER_LABEL, dockerArgs, killAll, reapOrphans, redactLog, sandboxStep } from "../src/sandbox.mjs";
import { JUDGE_DIR, JUDGE_NODE, JUDGE_SCRIPT } from "../src/judge.mjs";
import { loadConfig } from "../src/config.mjs";
import { registryClient } from "../src/client.mjs";
import { unpack } from "../src/unpack.mjs";
import { packCanonical } from "../src/pack.mjs";

test("OME-1873: nested-quantifier and empty-match demo.redact patterns are rejected and redactLog finishes in <100ms", () => {
  assert.equal(isSafeRedactPattern("([a-z0-9-]+)+$"), false);
  assert.equal(isSafeRedactPattern("(a+)+"), false);
  assert.equal(isSafeRedactPattern("(a|aa)+"), false);
  assert.equal(isSafeRedactPattern("a*"), false); // matches empty string
  assert.equal(isSafeRedactPattern("secret-[0-9]{4,8}"), true);

  const hostileSubject = "omega-hub-judge/v1 begin " + "a".repeat(45) + "!";
  const t0 = Date.now();
  const redactedText = redactText(hostileSubject, ["(a+)+$"]);
  const redactedLog = redactLog(hostileSubject);
  const elapsed = Date.now() - t0;
  assert.ok(elapsed < 100, `expected <100ms, got ${elapsed}ms`);
  assert.equal(redactedText, hostileSubject);
  assert.ok(redactedLog.includes("omega-hub-judge/v1"));
});

/**
 * A fake docker CLI for the stop and reap tests. `run` records the container's name and pid, then
 * stays in flight until `kill` sends it SIGTERM, when it exits 137 as the real CLI does for a killed
 * container. `ps` lists two containers; every other call is recorded.
 */
function fakeDocker(dir) {
  const file = path.join(dir, "docker");
  writeFileSync(file, `#!/bin/sh
D='${dir}'
case "$1" in
  run)
    name=; prev=
    for arg in "$@"; do [ "$prev" = --name ] && name=$arg; prev=$arg; done
    echo "$name" >> "$D/started"
    trap 'exit 137' TERM
    cat > /dev/null
    echo $$ > "$D/$name.pid"
    while :; do sleep 0.05; done ;;
  kill)
    echo "kill $2" >> "$D/calls"
    [ -f "$D/$2.pid" ] && kill -TERM "$(cat "$D/$2.pid")" ;;
  ps)
    echo "$*" >> "$D/calls"
    printf 'c1\\nc2\\n' ;;
  *)
    echo "$*" >> "$D/calls" ;;
esac
`);
  chmodSync(file, 0o755);
  return file;
}

const lines = (file) => (existsSync(file) ? readFileSync(file, "utf8").trim().split("\n").filter(Boolean) : []);

async function waitFor(check, ms = 10_000) {
  const until = Date.now() + ms;
  while (!check()) {
    if (Date.now() > until) throw new Error("timed out waiting for the fake container");
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
}

test("OME-1879: a stop while the test-run container is in flight ends in InfraError, with no judge finding and no demo container", async () => {
  const dir = mkdtempSync(path.join(tmpdir(), "ohc-stop-"));
  try {
    const docker = fakeDocker(dir);
    const bundle = packCanonical(
      new Map([["omega.hub.json", Buffer.from(JSON.stringify({ id: "demo-1", test: "test.mjs" }))], ["test.mjs", Buffer.from("")]]),
      new Map(),
    ).bundle;
    let stopping = false;
    const step = sandboxStep({
      jobId: "12345678-aaaa-bbbb",
      attempt: 2,
      image: "omega-hub-runner:test",
      id: "demo-1",
      source: "",
      bundle,
      manifest: {},
      timeoutMs: 60_000,
      docker,
      env: { PATH: process.env.PATH },
      isStopping: () => stopping,
    });
    // The test run's container is running when the checker is told to stop (src/main.mjs stop()).
    await waitFor(() => existsSync(path.join(dir, "ohc-12345678-a2.pid")));
    stopping = true;
    const stoppedAt = Date.now();
    killAll();
    await assert.rejects(step, (error) => error instanceof InfraError && /shutting down/.test(error.message));
    assert.ok(Date.now() - stoppedAt < 10_000, "the stop itself ended the run, long before its 60 s deadline");
    assert.deepEqual(lines(path.join(dir, "started")), ["ohc-12345678-a2"], "no container starts after the stop");
    assert.deepEqual(lines(path.join(dir, "calls")), ["kill ohc-12345678-a2"], "the stop killed the run through the docker CLI that started it");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("OME-1879: a restarted checker reaps only its own leftover containers, never a peer replica's", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "ohc-reap-"));
  try {
    const docker = fakeDocker(dir);
    const env = { PATH: process.env.PATH };
    assert.deepEqual(reapOrphans({ docker, env }), [], "no owner, nothing reaped");
    assert.deepEqual(lines(path.join(dir, "calls")), []);
    assert.deepEqual(reapOrphans({ owner: "hub-checker-7d9f-x2", docker, env }), ["c1", "c2"]);
    assert.deepEqual(lines(path.join(dir, "calls")), [
      `ps -aq --filter label=${CHECKER_LABEL}=1 --filter label=${OWNER_LABEL}=hub-checker-7d9f-x2`,
      "rm -f c1 c2",
    ]);
    const labels = (argv) => argv.flatMap((arg, index) => (arg === "--label" ? [argv[index + 1]] : []));
    assert.deepEqual(labels(dockerArgs({ name: "ohc-1-a1", image: "img:1", id: "x", owner: "hub-checker-7d9f-x2" })), [`${CHECKER_LABEL}=1`, `${OWNER_LABEL}=hub-checker-7d9f-x2`]);
    assert.deepEqual(labels(dockerArgs({ name: "ohc-1-a1", image: "img:1", id: "x" })), [`${CHECKER_LABEL}=1`]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("OME-1879: the container owner survives a worker restart: OMEGA_HUB_CHECKER_ID, else the host name, never the pid", () => {
  const base = { OMEGA_HUB_CHECKER_TOKEN: "tok", OMEGA_HUB_RUNNER_IMAGE: "img:1" };
  assert.equal(loadConfig(base).containerOwner, hostname());
  assert.equal(loadConfig({ ...base, OMEGA_HUB_CHECKER_ID: "hub-checker-7d9f-x2" }).containerOwner, "hub-checker-7d9f-x2");
});

const HAVE_TIMEOUT = spawnSync("/bin/sh", ["-c", "command -v timeout"]).status === 0;

test("OME-1879: the judge's in-container deadline starts the judge node (through env, not as a program named HOME=...) and kills a CLI past it", { skip: HAVE_TIMEOUT ? false : "no timeout(1) on this host" }, () => {
  const dir = mkdtempSync(path.join(tmpdir(), "ohc-deadline-"));
  try {
    mkdirSync(path.join(dir, "home"));
    writeFileSync(path.join(dir, "children.cjs"), "");
    writeFileSync(path.join(dir, "cli.mjs"), 'console.log(JSON.stringify({ home: process.env.HOME, args: process.argv.slice(2) }));\nif (process.argv.includes("hang")) setInterval(() => {}, 1000);\n');
    // The judge script's own CLI line, with the runner image's paths swapped for this host's.
    const line = JUDGE_SCRIPT.split("\n").find((item) => item.startsWith("OHC_OUT="));
    assert.ok(line?.includes("timeout -s KILL"), JUDGE_SCRIPT);
    const hostLine = line.replaceAll(JUDGE_NODE, process.execPath).replaceAll(JUDGE_DIR, dir).replace("/omega/packages/cli/dist/index.js", path.join(dir, "cli.mjs"));
    const run = (entry, secs) => {
      const out = spawnSync("/bin/sh", ["-c", `${hostLine}\nOHC_CODE=$?\nprintf '%s\\n%s\\n' "$OHC_CODE" "$OHC_OUT"`], {
        env: { PATH: process.env.PATH, OMEGA_HUB_ENTRY_ID: entry, OMEGA_HUB_TIMEOUT_SECS: secs }, encoding: "utf8", timeout: 30_000,
      });
      const [code, ...rest] = out.stdout.split("\n");
      return { code, out: rest.join("\n").trim(), stderr: out.stderr };
    };
    const ok = run("good-agent", "20");
    assert.equal(ok.code, "0", `the judge node did not start: ${ok.stderr}`);
    assert.deepEqual(JSON.parse(ok.out), { home: path.join(dir, "home"), args: ["hub", "check", "good-agent", "--json"] });
    const hung = run("hang", "1");
    assert.equal(hung.code, "137", `a CLI past the deadline is killed: ${hung.stderr}`);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("OME-1879: dockerArgs hardens tmpfs noexec/nosuid/nodev, swap cap, ulimits, and timeout env", () => {
  const args = dockerArgs({ name: "ohc-1234-a2", image: "img:1", id: "demo", timeoutMs: 120_000, runtime: "runsc" });
  assert.ok(args.includes("/tmp:rw,noexec,nosuid,nodev,size=256m"));
  assert.ok(args.includes("/work:rw,noexec,nosuid,nodev,size=64m,uid=10001"));
  assert.ok(args.includes("--memory-swap"));
  assert.ok(args.includes("--ulimit"));
  assert.ok(args.includes("--runtime"));
  assert.ok(args.includes("runsc"));
  assert.ok(args.includes("OMEGA_HUB_TIMEOUT_SECS=120"));
});

test("OME-1879: config defaults healthHost to 127.0.0.1 and validates numeric env vars", () => {
  const cfg = loadConfig({ OMEGA_HUB_CHECKER_TOKEN: "tok", OMEGA_HUB_RUNNER_IMAGE: "img:1" });
  assert.equal(cfg.healthHost, "127.0.0.1");
  assert.throws(
    () => loadConfig({ OMEGA_HUB_CHECKER_TOKEN: "tok", OMEGA_HUB_RUNNER_IMAGE: "img:1", OMEGA_HUB_POLL_MS: "NaN" }),
    /OMEGA_HUB_POLL_MS/,
  );
});

test("OME-1879: client refuses non-https remote baseUrl and cross-origin claim URLs", async () => {
  assert.throws(
    () => registryClient({ baseUrl: "http://evil.example.com", token: "tok", checkerId: "c1" }),
    /https/,
  );
  const client = registryClient({
    baseUrl: "https://hub.example.com",
    token: "tok",
    checkerId: "c1",
    fetchImpl: async () => new Response("", { status: 200 }),
  });
  await assert.rejects(
    () => client.bytes("https://attacker.example.com/steal"),
    /cross-origin/,
  );
});

function makeTar(entries) {
  const blocks = [];
  for (const { name, type = "0", data = Buffer.alloc(0) } of entries) {
    const header = Buffer.alloc(512, 0);
    header.write(name, 0, 100, "utf8");
    header.write("0000644\0", 100, 8, "ascii");
    header.write("0000000\0", 108, 8, "ascii");
    header.write("0000000\0", 116, 8, "ascii");
    header.write(data.length.toString(8).padStart(11, "0") + "\0", 124, 12, "ascii");
    header.write("00000000000\0", 136, 12, "ascii");
    header.fill(0x20, 148, 156);
    header.write(type, 156, 1, "ascii");
    header.write("ustar\0", 257, 6, "ascii");
    header.write("00", 263, 2, "ascii");
    let sum = 0;
    for (const byte of header) sum += byte;
    header.write(sum.toString(8).padStart(6, "0") + "\0 ", 148, 8, "ascii");
    blocks.push(header);
    if (data.length > 0) {
      blocks.push(data);
      const pad = (512 - (data.length % 512)) % 512;
      if (pad) blocks.push(Buffer.alloc(pad, 0));
    }
  }
  blocks.push(Buffer.alloc(1024, 0));
  return gzipSync(Buffer.concat(blocks));
}

test("OME-1879: unpack rejects file/directory conflicts and file names ending in '/' with a path finding", () => {
  const conflictArchive = makeTar([
    { name: "omega.hub.json", data: Buffer.from("{}") },
    { name: "foo", data: Buffer.from("file") },
    { name: "foo/bar.txt", data: Buffer.from("nested") },
  ]);
  const res1 = unpack(conflictArchive, { tier: "community" });
  assert.ok(res1.findings.some((f) => f.rule === "path" && f.file === "foo"));

  const trailingSlashArchive = makeTar([
    { name: "omega.hub.json", data: Buffer.from("{}") },
    { name: "badfile/", type: "0", data: Buffer.from("x") },
  ]);
  const res2 = unpack(trailingSlashArchive, { tier: "community" });
  assert.ok(res2.findings.some((f) => f.rule === "path"));
});
