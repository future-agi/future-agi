import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const WORKFLOW = readFileSync(
  new URL("../../.github/workflows/e2e-coverage.yml", import.meta.url),
  "utf8",
);

test("e2e-coverage workflow runs on pull_request with read-only permissions and no secrets", () => {
  assert.match(WORKFLOW, /^on:\n  pull_request:/m);
  assert.doesNotMatch(WORKFLOW, /pull_request_target/);
  assert.match(WORKFLOW, /^permissions:\n  contents: read$/m);
  assert.doesNotMatch(WORKFLOW, /secrets\./);
  assert.match(WORKFLOW, /persist-credentials: false/);
});

test("e2e-coverage workflow pins actions to full commit SHAs", () => {
  const uses = [...WORKFLOW.matchAll(/uses:\s*(\S+)/g)].map((m) => m[1]);
  assert.ok(uses.length > 0);
  for (const ref of uses) {
    assert.match(ref, /^[\w.-]+\/[\w.-]+@[0-9a-f]{40}$/);
  }
});

test("e2e-coverage workflow runs e2e-coverage.mjs with env-passed PR metadata", () => {
  assert.match(WORKFLOW, /node e2e\/scripts\/e2e-coverage\.mjs/);
  assert.match(WORKFLOW, /BASE_SHA: \$\{\{ github\.event\.pull_request\.base\.sha \}\}/);
  assert.match(WORKFLOW, /HEAD_SHA: \$\{\{ github\.event\.pull_request\.head\.sha \}\}/);
  assert.match(WORKFLOW, /PR_TITLE: \$\{\{ github\.event\.pull_request\.title \}\}/);
  assert.match(WORKFLOW, /PR_BODY: \$\{\{ github\.event\.pull_request\.body \}\}/);
  assert.match(WORKFLOW, /--base "\$BASE_SHA"/);
  assert.match(WORKFLOW, /--head "\$HEAD_SHA"/);
  assert.match(WORKFLOW, /--body "\$body_file"/);
});
