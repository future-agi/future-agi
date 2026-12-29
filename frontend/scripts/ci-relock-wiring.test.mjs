/* eslint-env node */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { parse } from "yaml";

// When `yarn install --frozen-lockfile` fails on a same-repository PR because
// yarn.lock is out of date with package.json, quality-and-tests regenerates
// the lockfile and uploads it as a patch the author applies.

const scriptsDir = path.dirname(fileURLToPath(import.meta.url));
const workflowPath = path.resolve(
  scriptsDir,
  "../../.github/workflows/frontend-develop.yml",
);
const workflow = parse(fs.readFileSync(workflowPath, "utf8"));
const job = workflow.jobs["quality-and-tests"];
const { steps } = job;

const WORKFLOW_NAME = "Frontend Develop Branch Pipeline";
const CONDITION =
  "failure() && steps.install.outcome == 'failure'" +
  " && github.event_name == 'pull_request'" +
  ` && github.workflow == '${WORKFLOW_NAME}'` +
  " && github.event.pull_request.head.repo.full_name == github.repository";
const UPLOAD_ACTION =
  "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02";

const installIndex = steps.findIndex(
  (step) => step.name === "Install dependencies",
);
const relockIndex = steps.findIndex(
  (step) => step.name === "Re-lock the frontend dependencies",
);
const uploadIndex = steps.findIndex(
  (step) => step.with?.name === "frontend-lock-patch",
);
const install = steps[installIndex];
const relock = steps[relockIndex];
const upload = steps[uploadIndex];

test("the install step keeps its frozen install and gains an id", () => {
  assert.ok(install, "Install dependencies step not found");
  assert.equal(install.id, "install");
  assert.equal(install.run, "yarn install --frozen-lockfile");
});

test("both new steps run only after a failed install on a same-repository PR", () => {
  assert.equal(workflow.name, WORKFLOW_NAME);
  assert.ok(relock, "re-lock step not found");
  assert.ok(upload, "upload step not found");
  assert.equal(relock.id, "relock");
  assert.equal(relock.if, CONDITION);
  // The upload also needs a non-empty patch, so a missing file is an error.
  assert.equal(
    upload.if,
    `${CONDITION} && steps.relock.outputs.patch == 'true'`,
  );
});

test("the re-lock may update the lockfile but runs no package scripts", () => {
  assert.equal(job.defaults.run["working-directory"], "frontend");
  assert.equal(relock["working-directory"], undefined);
  assert.match(
    relock.run,
    /^yarn install --non-interactive --ignore-scripts$/m,
  );
  assert.ok(!relock.run.includes("--frozen-lockfile"));
  assert.ok(!/\bgit (push|commit)\b/.test(relock.run));
  assert.match(relock.run, /^echo "patch=true" >> "\$GITHUB_OUTPUT"$/m);
});

test("the patch covers yarn.lock only", () => {
  const diffs = relock.run.match(/git diff\b[^\n]*/g) ?? [];
  assert.deepEqual(diffs, [
    "git diff --name-only -- yarn.lock)",
    'git diff --binary -- yarn.lock > "$RUNNER_TEMP/frontend-lock.patch"',
  ]);
  // An unchanged lockfile stops the step before a patch is written.
  assert.ok(
    relock.run.indexOf("exit 0") <
      relock.run.indexOf('> "$RUNNER_TEMP/frontend-lock.patch"'),
  );
});

test("the upload is SHA-pinned and keeps the patch for seven days", () => {
  assert.equal(upload.uses, UPLOAD_ACTION);
  assert.deepEqual(upload.with, {
    name: "frontend-lock-patch",
    path: "${{ runner.temp }}/frontend-lock.patch",
    "if-no-files-found": "error",
    "retention-days": 7,
  });
});

test("the checkout cannot push and permissions stay read-only", () => {
  const checkout = steps.find((step) =>
    step.uses?.startsWith("actions/checkout@"),
  );
  assert.equal(checkout.with["persist-credentials"], false);
  assert.deepEqual(workflow.permissions, { contents: "read" });
  assert.equal(job.permissions, undefined);
});

test("the new steps follow the install, before any lint, test or type check", () => {
  assert.ok(installIndex >= 0);
  assert.equal(relockIndex, installIndex + 1);
  assert.equal(uploadIndex, installIndex + 2);
  for (const name of [
    "Design system lint (changed lines)",
    "Lint (problems added by the change)",
    "Design system opt-outs",
    "Test the Vitest shard check",
    "Test contract code generation",
    "Type check (no new errors)",
  ]) {
    const index = steps.findIndex((step) => step.name === name);
    assert.ok(index > uploadIndex, `${name} must come after the upload`);
  }
});
