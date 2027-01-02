import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { parse } from "yaml";

const load = (file) =>
  parse(
    readFileSync(
      new URL(`../../.github/workflows/${file}`, import.meta.url),
      "utf8",
    ),
  );

// Merge-path jobs: a missing cap falls back to 360 minutes, above the queue's
// 240-minute check timeout.
const mergePath = [
  ["frontend-develop.yml", "quality-and-tests"],
  ["frontend-develop.yml", "build-check"],
  ["api-contracts.yml", "frontend-contracts"],
  ["api-contracts.yml", "backend-contracts"],
  ["backend-queue-ci.yml", "backend-tests"],
  ["agentcc-gateway-ci.yml", "gateway"],
  ["agentcc-gateway-ci.yml", "gateway-server-tests"],
  ["agentcc-gateway-ci.yml", "gateway-package-tests"],
  ["agentcc-gateway-ci.yml", "gateway-race"],
];
// Workflows whose jobs pick a schedule by comparing github.event.schedule to
// a literal: a cron moved without its literal silently stops that job.
const scheduled = ["reviewer-assigner.yml", "standalone-ci.yml"];
const coherence = ["frontend-develop.yml", "frontend-main.yml"];

test("merge-path jobs have a cap under the queue check timeout", () => {
  for (const [file, job] of mergePath) {
    const cap = load(file).jobs[job]["timeout-minutes"];
    assert.ok(
      Number.isInteger(cap) && cap >= 1 && cap <= 240,
      `${file} ${job}: ${cap}`,
    );
  }
});

test("frontend build caps stay coherent: the same build gets the same cap", () => {
  const develop = load("frontend-develop.yml").jobs;
  const main = load("frontend-main.yml").jobs;
  assert.equal(
    main["build-and-security"]["timeout-minutes"],
    develop["build-check"]["timeout-minutes"],
  );
});

test("job ifs and crons name the same schedules", () => {
  for (const file of scheduled) {
    const workflow = load(file);
    const crons = workflow.on.schedule.map((entry) => entry.cron);
    const referenced = new Set();
    for (const [name, job] of Object.entries(workflow.jobs)) {
      for (const [, literal] of String(job.if ?? "").matchAll(
        /github\.event\.schedule == '([^']*)'/g,
      )) {
        assert.ok(
          crons.includes(literal),
          `${file} ${name} compares an unscheduled cron: ${literal}`,
        );
        referenced.add(literal);
      }
    }
    assert.ok(crons.length > 0, file);
    for (const cron of crons)
      assert.ok(referenced.has(cron), `${file}: no job runs on ${cron}`);
  }
});

test("a change to any workflow read here starts this self-test", () => {
  const harness = load("e2e-harness-selftest.yml");
  const files = new Set([
    ...mergePath.map(([file]) => file),
    ...scheduled,
    ...coherence,
  ]);
  for (const { paths } of [harness.on.pull_request, harness.on.push]) {
    for (const file of files)
      assert.ok(paths.includes(`.github/workflows/${file}`), file);
  }
});
