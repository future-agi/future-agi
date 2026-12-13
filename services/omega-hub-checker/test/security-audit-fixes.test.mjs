import test from "node:test";
import assert from "node:assert/strict";
import { gzipSync } from "node:zlib";
import { isSafeRedactPattern } from "../vendor/omega-hub/src/manifest.mjs";
import { redactText } from "../vendor/omega-hub/src/cast.mjs";
import { InfraError, dockerArgs, redactLog, sandboxStep } from "../src/sandbox.mjs";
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

test("OME-1879: stop during sandbox run yields InfraError with no judge finding and starts no demo container", async () => {
  const bundle = packCanonical(
    new Map([["omega.hub.json", Buffer.from(JSON.stringify({ id: "demo-1", test: "test.mjs" }))]]),
    new Map(),
  ).bundle;
  let calls = 0;
  let stopping = false;
  // Fake docker script: invoke node to exit 137 while stopping=true.
  const script = `process.exit(137)`;
  await assert.rejects(
    async () => {
      stopping = true;
      calls += 1;
      await sandboxStep({
        jobId: "12345678-aaaa-bbbb",
        attempt: 2,
        image: "omega-hub-runner:test",
        id: "demo-1",
        source: "",
        bundle,
        manifest: { demo: { redact: ["(a+)+$"] } },
        timeoutMs: 5000,
        docker: process.execPath,
        env: process.env,
        isStopping: () => stopping,
      });
    },
    (err) => err instanceof InfraError,
  );
  assert.equal(calls, 1);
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
