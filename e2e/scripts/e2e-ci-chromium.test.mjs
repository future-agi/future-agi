// Every E2E CI job that installs Chromium skips apt while the browser starts
// without it, and keys the browser cache by the installed Playwright version, so
// one entry on main serves dev, main and the merge queue (a merge group reads
// only its own ref's and the default branch's caches).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { parse } from "yaml";

const workflow = parse(
  readFileSync(
    new URL("../../.github/workflows/e2e-ci.yml", import.meta.url),
    "utf8",
  ),
);
const KEY =
  "playwright-${{ runner.os }}-${{ hashFiles('e2e/node_modules/playwright-core/package.json') }}";
const PROBE = `node -e "require('@playwright/test').chromium.launch().then((browser) => browser.close())"`;

const installs = Object.entries(workflow.jobs).flatMap(
  ([job, { steps = [] }]) =>
    steps
      .map((step, index) => ({ job, step, index, steps }))
      .filter(({ step }) => step.name === "Install Chromium"),
);

test("the four Chromium installs are found", () => {
  assert.deepEqual(installs.map(({ job }) => job).sort(), [
    "campaign-executor",
    "e2e",
    "error-feed",
    "skills",
  ]);
});

for (const { job, step, index, steps } of installs) {
  test(`${job}: apt runs only when the browser does not start`, () => {
    const lines = step.run
      .trim()
      .split("\n")
      .map((line) => line.trim());
    assert.equal(lines[0], "npx playwright install chromium");
    assert.equal(lines[1], `if ! ${PROBE}; then`);
    assert.equal(lines.at(-2), "npx playwright install-deps chromium");
    assert.equal(lines.at(-1), "fi");
    assert.ok(!step.run.includes("--with-deps"), job);
  });

  test(`${job}: the browser cache before it is keyed by the Playwright version`, () => {
    const restore = steps[index - 1];
    assert.equal(restore.name, "Restore Playwright browser cache");
    assert.match(restore.uses, /^actions\/cache\/restore@/);
    assert.equal(restore.with.path, "~/.cache/ms-playwright");
    assert.equal(restore.with.key, KEY);
  });
}

test("the e2e job saves the cache from dev and main pushes and the nightly run, on a miss", () => {
  const { steps } = workflow.jobs.e2e;
  const save = steps.find(
    (step) => step.name === "Save Playwright browser cache",
  );
  assert.equal(
    save.if,
    "(github.event_name == 'push' || github.event_name == 'schedule') && steps.pw-cache.outputs.cache-hit != 'true'",
  );
  assert.equal(save.with.key, KEY);
  assert.equal(save.with.path, "~/.cache/ms-playwright");
});
