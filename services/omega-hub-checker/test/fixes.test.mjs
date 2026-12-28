/** The fix of a finding says what to do in the folder; a command that needs a checkout of Omega says so. */
import assert from "node:assert/strict";
import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { block } from "../src/findings.mjs";
import { packCanonical } from "../src/pack.mjs";
import { checkSubmission } from "../src/pipeline.mjs";
import { sandboxStep } from "../src/sandbox.mjs";
import { unpack } from "../src/unpack.mjs";
import { README_SECTIONS } from "../vendor/omega-hub/src/schema.mjs";
import { CHECKER, fixture, job, passingSandbox, registry, upload } from "./helpers.mjs";

const without = (...names) => new Map([...fixture("good")].filter(([rel]) => !names.includes(rel)));

test("an upload without a README is told which sections to write, and names no command", async () => {
  const { report } = await checkSubmission({
    job: job(), raw: upload(without("README.md")), registry: registry(), sandbox: passingSandbox, checker: CHECKER,
  });
  const missing = report.steps.flatMap((step) => step.findings).find((item) => item.rule === "R8");
  assert.match(missing.message, /README\.md is missing/);
  for (const section of README_SECTIONS) assert.ok(missing.fix.includes(section), missing.fix);
  assert.doesNotMatch(missing.fix, /omega hub/);
});

test("an upload that does not open, or holds no manifest, is told how to pack the folder", () => {
  const cut = unpack(upload(fixture("good")).subarray(0, 200), { tier: "community" });
  const bare = ["entry", "folder", "root"].map((layout) => unpack(upload(without("omega.hub.json"), { layout }), { tier: "community" }));
  for (const { findings } of bare) assert.match(findings[0].message, /^no omega\.hub\.json/);
  for (const { findings } of [cut, ...bare]) {
    assert.equal(findings.length, 1);
    assert.match(findings[0].fix, /^pack the .*folder.* as \.tar\.gz or \.zip/);
  }
});

test("a failed test is told how to start it without the command line of a checkout", () => {
  const { id, fix } = block("sandbox-run", "R14", "main.test.mjs", "the keyless test failed", { fix: "run it: omega hub check good-agent" });
  assert.match(fix, /run: node --test main\.test\.mjs\. In a checkout of Omega: omega hub check good-agent$/);
  assert.equal(id, block("sandbox-run", "R14", "main.test.mjs", "the keyless test failed").id, "the fix is no part of the id");
});

test("another command of a checkout says that it needs one, and other fixes stay as they are", () => {
  const recorded = block("manifest", "R6", "demo.cast", "stale", { fix: "omega hub check good-agent --record" });
  assert.equal(recorded.fix, "omega hub check good-agent --record. This command needs a checkout of Omega");
  assert.equal(block("manifest", "R1", "omega.hub.json", "wrong", { fix: "remove it" }).fix, "remove it");
});

test("the log says which rule counts in each run, and why the demo run has no test file", async () => {
  const dir = mkdtempSync(path.join(tmpdir(), "ohc-fixes-"));
  try {
    const docker = path.join(dir, "docker");
    writeFileSync(docker, "#!/bin/sh\n[ \"$1\" = run ] && cat > /dev/null\nexit 0\n");
    chmodSync(docker, 0o755);
    const { log } = await sandboxStep({
      jobId: "deadbeef-0001", image: "x", id: "good-agent", source: "", bundle: packCanonical(fixture("good")).bundle, manifest: {},
      timeoutMs: 20_000, docker, env: { PATH: process.env.PATH },
    });
    assert.match(log, /== test run \(R14\) ==\nOnly what rule R14 says counts here\.\n/);
    assert.match(log, /== demo run \(R15\) ==\nOnly what rule R15 says counts here\. This run has no test file on purpose/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
