import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { parse } from "yaml";

const file = ".github/workflows/frontend-develop.yml";
const workflow = parse(
  readFileSync(new URL(`../../${file}`, import.meta.url), "utf8"),
);
const { jobs } = workflow;
const workers = ["quality-and-tests", "vitest", "build-check"];
const landed = jobs.changes.steps.find((step) => step.id === "landed");
const filter = jobs.changes.steps.find((step) => step.id === "filter");
const verdict = jobs["frontend-develop-pass"];

test("only frontend quality, build, selection and verdict can run on a merge group", () => {
  assert.deepEqual(workflow.on.merge_group.types, ["checks_requested"]);
  // A pull request re-run leaves the pull request's group for one keyed by its run ID and never cancels,
  // so it cannot cancel the current head's run; merge-group runs, re-runs included, never cancel.
  assert.equal(
    workflow.concurrency.group,
    "frontend-develop-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && github.ref || github.event.merge_group.head_sha || github.run_id }}",
  );
  assert.equal(
    workflow.concurrency["cancel-in-progress"],
    "${{ github.event_name == 'pull_request' && github.run_attempt == '1' }}",
  );
  const notDraft =
    "(github.event_name != 'pull_request' || !github.event.pull_request.draft)";
  assert.deepEqual(
    Object.fromEntries(
      Object.entries(jobs).map(([name, job]) => [name, job.if]),
    ),
    {
      changes: undefined,
      "quality-and-tests": `needs.changes.outputs.frontend == 'true' && ${notDraft}`,
      vitest: `needs.changes.outputs.frontend == 'true' && ${notDraft}`,
      "vitest-count": "${{ !cancelled() && needs.vitest.result != 'skipped' }}",
      "build-check": `needs.changes.outputs.frontend == 'true' && ${notDraft}`,
      "frontend-develop-pass": "${{ always() }}",
      "performance-tests": "github.event_name == 'pull_request'",
      "develop-summary": "always() && github.event_name != 'merge_group'",
    },
  );
  for (const name of workers) assert.equal(jobs[name].needs, "changes");
  const checkoutOf = (name) =>
    jobs[name].steps.find((step) => step.uses?.startsWith("actions/checkout@"));
  // The gate diffs the PR head itself; the workers still test the default merge ref on PRs.
  const gateEvents =
    "github.event_name == 'merge_group' || github.event_name == 'pull_request'";
  const gateCheckout = checkoutOf("changes");
  assert.equal(gateCheckout.if, gateEvents);
  assert.deepEqual(gateCheckout.with, {
    ref: "${{ github.event.merge_group.head_sha || github.event.pull_request.head.sha }}",
    "fetch-depth": 1,
    "sparse-checkout": ".github/workflows",
    "persist-credentials": false,
  });
  for (const name of [...workers, "vitest-count"]) {
    assert.equal(
      checkoutOf(name).with.ref,
      "${{ github.event.merge_group.head_sha }}",
    );
  }
  // Every PR must report the aggregate, so relevance is decided in the job, not by a trigger filter.
  // ready_for_review starts the full run after a draft's run skipped the checks.
  assert.deepEqual(workflow.on.pull_request, {
    types: ["opened", "synchronize", "reopened", "ready_for_review"],
  });
  const queuePaths = [...filter.run.matchAll(/^\s*'([^']+)'\s*$/gm)].map(
    (match) => match[1],
  );
  assert.deepEqual(queuePaths, workflow.on.push.paths);
  assert.equal(landed.if, gateEvents);
  assert.equal(landed.with["result-encoding"], "string");
  assert.equal(landed.with.retries, 3);
  assert.equal(filter.env.BASE_SHA, "${{ steps.landed.outputs.result }}");
  assert.equal(
    filter.env.HEAD_SHA,
    "${{ github.event.merge_group.head_sha || github.event.pull_request.head.sha }}",
  );
  assert.equal(
    jobs.changes.outputs.frontend,
    "${{ steps.filter.outputs.frontend }}",
  );
});

test("relevance follows the whole unlanded diff, not just the last queue entry", async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "frontend-queue-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const origin = path.join(dir, "origin");
  mkdirSync(origin);
  const git = (...args) =>
    execFileSync("git", ["-C", origin, ...args], { encoding: "utf8" }).trim();
  function commit(name) {
    mkdirSync(path.dirname(path.join(origin, name)), { recursive: true });
    writeFileSync(path.join(origin, name), name);
    git("add", "--", name);
    git(
      "-c",
      "user.name=Fixture",
      "-c",
      "user.email=fixture@example.invalid",
      "-c",
      "commit.gpgSign=false",
      "commit",
      "-qm",
      name,
    );
    return git("rev-parse", "HEAD");
  }
  git("init", "-q", "-b", "dev");
  const base = commit("README.md");
  git("switch", "-qc", "queue");
  const earlier = commit("frontend/src/nested/view.jsx");
  git("branch", "first", earlier);
  const combined = commit("futureagi/backend.py");
  const output = path.join(dir, "output");
  const selectBase = Object.getPrototypeOf(async function () {}).constructor(
    "github",
    "context",
    landed.with.script,
  );
  function resolveBase(head_sha, base_sha) {
    const repo = { owner: "org", repo: "repo" };
    return selectBase(
      {
        async request(route, params) {
          assert.equal(route, "GET /repos/{owner}/{repo}/compare/{basehead}");
          assert.deepEqual(params, {
            ...repo,
            basehead: `dev...${head_sha}`,
            per_page: 1,
          });
          return {
            data: {
              base_commit: { sha: git("rev-parse", "dev") },
              merge_base_commit: { sha: git("merge-base", "dev", head_sha) },
            },
          };
        },
      },
      {
        repo,
        payload: {
          merge_group: { head_sha, base_sha, base_ref: "refs/heads/dev" },
        },
      },
    );
  }
  async function expectPlan(ref, head_sha, base_sha, expected) {
    const landedSha = await resolveBase(head_sha, base_sha);
    const checkout = mkdtempSync(path.join(dir, "candidate-"));
    execFileSync("git", [
      "clone",
      "--quiet",
      "--branch",
      ref,
      "--depth=1",
      `file://${origin}`,
      checkout,
    ]);
    writeFileSync(output, "");
    const result = spawnSync("bash", ["-c", filter.run], {
      cwd: checkout,
      encoding: "utf8",
      env: {
        ...process.env,
        GITHUB_EVENT_NAME: "merge_group",
        GITHUB_SHA: head_sha,
        HEAD_SHA: head_sha,
        BASE_SHA: landedSha,
        GITHUB_OUTPUT: output,
      },
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, "utf8").trim(), `frontend=${expected}`);
  }
  await expectPlan("first", earlier, base, true); // Frontend change alone.
  await expectPlan("queue", combined, earlier, true); // Backend entry behind an unlanded frontend entry.
  git("branch", "-f", "dev", earlier);
  git("switch", "-q", "dev");
  commit("frontend/landed-only.jsx"); // Target tip moved beyond its merge base with the group.
  await expectPlan("queue", combined, earlier, false); // Only the backend change is still unlanded.
  await assert.rejects(
    resolveBase(earlier, base),
    /Empty merge group: head already landed/,
  );
  for (const event of ["push", "schedule", "workflow_dispatch"]) {
    writeFileSync(output, "");
    execFileSync("bash", ["-c", filter.run], {
      env: { ...process.env, GITHUB_EVENT_NAME: event, GITHUB_OUTPUT: output },
    });
    assert.equal(readFileSync(output, "utf8").trim(), "frontend=true");
  }

  const repo = { owner: "org", repo: "repo" };
  for (const base_ref of ["dev", "refs/tags/dev"]) {
    await assert.rejects(
      selectBase(
        {},
        { repo, payload: { merge_group: { head_sha: combined, base_ref } } },
      ),
    );
  }
  await assert.rejects(
    selectBase(
      {
        async request() {
          return { data: {} };
        },
      },
      {
        repo,
        payload: {
          merge_group: { head_sha: combined, base_ref: "refs/heads/dev" },
        },
      },
    ),
  );

  const guardCheckout = mkdtempSync(path.join(dir, "guard-candidate-"));
  execFileSync("git", [
    "clone",
    "--quiet",
    "--branch",
    "queue",
    "--depth=1",
    `file://${origin}`,
    guardCheckout,
  ]);
  for (const env of [
    { BASE_SHA: "", GITHUB_SHA: combined },
    { BASE_SHA: "HEAD", GITHUB_SHA: combined },
    { BASE_SHA: "0".repeat(40), GITHUB_SHA: combined },
    { BASE_SHA: base, GITHUB_SHA: earlier },
  ]) {
    writeFileSync(output, "");
    const result = spawnSync("bash", ["-c", filter.run], {
      cwd: guardCheckout,
      encoding: "utf8",
      env: {
        ...process.env,
        GITHUB_EVENT_NAME: "merge_group",
        HEAD_SHA: combined,
        GITHUB_OUTPUT: output,
        ...env,
      },
    });
    assert.notEqual(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, "utf8"), "");
  }
});

test("a pull request reports relevance from its own diff against the merge base", async (t) => {
  const dir = mkdtempSync(path.join(tmpdir(), "frontend-pr-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const origin = path.join(dir, "origin");
  mkdirSync(origin);
  const git = (...args) =>
    execFileSync("git", ["-C", origin, ...args], { encoding: "utf8" }).trim();
  function commit(name) {
    mkdirSync(path.dirname(path.join(origin, name)), { recursive: true });
    writeFileSync(path.join(origin, name), name);
    git("add", "--", name);
    git(
      "-c",
      "user.name=Fixture",
      "-c",
      "user.email=fixture@example.invalid",
      "-c",
      "commit.gpgSign=false",
      "commit",
      "-qm",
      name,
    );
    return git("rev-parse", "HEAD");
  }
  git("init", "-q", "-b", "dev");
  const forkPoint = commit("README.md");
  git("branch", "empty", forkPoint); // A PR whose head is already on its base.
  git("switch", "-qc", "frontend-pr");
  const frontendHead = commit("frontend/src/nested/view.jsx");
  git("switch", "-q", "dev");
  git("switch", "-qc", "backend-pr");
  const backendHead = commit("futureagi/backend.py");
  git("switch", "-q", "dev");
  const baseTip = commit("frontend/landed-only.jsx"); // The base moved on with frontend work after both PRs branched.

  const repo = { owner: "org", repo: "repo" };
  const selectBase = Object.getPrototypeOf(async function () {}).constructor(
    "github",
    "context",
    landed.with.script,
  );
  const prPayload = (base, head) => ({
    pull_request: {
      base: { ref: "dev", sha: base },
      head: { ref: "pr", sha: head },
    },
  });
  function resolveBase(head) {
    return selectBase(
      {
        async request(route, params) {
          assert.equal(route, "GET /repos/{owner}/{repo}/compare/{basehead}");
          assert.deepEqual(params, {
            ...repo,
            basehead: `${baseTip}...${head}`,
            per_page: 1,
          });
          return {
            data: {
              base_commit: { sha: baseTip },
              merge_base_commit: { sha: git("merge-base", baseTip, head) },
            },
          };
        },
      },
      { repo, payload: prPayload(baseTip, head) },
    );
  }
  const output = path.join(dir, "output");
  const testMerge = "f".repeat(40); // GITHUB_SHA on a PR is the test merge, never the head.
  function clone(ref) {
    const checkout = mkdtempSync(path.join(dir, "candidate-"));
    execFileSync("git", [
      "clone",
      "--quiet",
      "--branch",
      ref,
      "--depth=1",
      `file://${origin}`,
      checkout,
    ]);
    return checkout;
  }
  function runFilter(checkout, env) {
    writeFileSync(output, "");
    const result = spawnSync("bash", ["-c", filter.run], {
      cwd: checkout,
      encoding: "utf8",
      env: {
        ...process.env,
        GITHUB_EVENT_NAME: "pull_request",
        GITHUB_SHA: testMerge,
        GITHUB_OUTPUT: output,
        ...env,
      },
    });
    return { result, written: readFileSync(output, "utf8") };
  }

  for (const [ref, head, expected] of [
    ["frontend-pr", frontendHead, true],
    ["backend-pr", backendHead, false], // The base tip's own frontend commit is not this PR's change.
    ["empty", forkPoint, false], // Nothing to test, but the PR still gets a verdict.
  ]) {
    const mergeBase = await resolveBase(head); // Resolves, rather than throwing, for the empty PR too.
    assert.equal(mergeBase, forkPoint);
    const { result, written } = runFilter(clone(ref), {
      HEAD_SHA: head,
      BASE_SHA: mergeBase,
    });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(written.trim(), `frontend=${expected}`);
  }

  await assert.rejects(
    selectBase({}, { repo, payload: prPayload(baseTip, "HEAD") }),
    /Invalid pull request base or head SHA/,
  );
  await assert.rejects(
    selectBase({}, { repo, payload: prPayload(undefined, frontendHead) }),
    /Invalid pull request base or head SHA/,
  );
  await assert.rejects(
    selectBase(
      {
        async request() {
          return { data: {} };
        },
      },
      {
        repo,
        payload: prPayload(baseTip, frontendHead),
      },
    ),
    /Cannot resolve merge base/,
  );
  await assert.rejects(
    selectBase(
      {
        async request() {
          return { data: { merge_base_commit: { sha: "HEAD" } } };
        },
      },
      {
        repo,
        payload: prPayload(baseTip, frontendHead),
      },
    ),
    /Invalid merge base/,
  );
  await assert.rejects(
    selectBase({}, { repo, payload: {} }),
    /Expected a merge_group or pull_request event/,
  );

  const guardCheckout = clone("frontend-pr");
  for (const env of [
    { HEAD_SHA: frontendHead, BASE_SHA: "" },
    { HEAD_SHA: frontendHead, BASE_SHA: "HEAD" },
    { HEAD_SHA: "", BASE_SHA: forkPoint },
    { HEAD_SHA: backendHead, BASE_SHA: forkPoint }, // The checkout is not the PR head.
    { HEAD_SHA: testMerge, BASE_SHA: forkPoint }, // Matching GITHUB_SHA is not enough on a PR.
    // The case that pins the PR-head guard: HEAD_SHA is a real commit that the
    // base fetch brings in, but it is not the checkout. Without the guard the
    // diff of forkPoint against itself succeeds and writes frontend=false, on any
    // git version. The two cases above can also fail for a missing object.
    { HEAD_SHA: forkPoint, BASE_SHA: forkPoint },
  ]) {
    const { result, written } = runFilter(guardCheckout, env);
    assert.notEqual(result.status, 0, result.stderr);
    assert.equal(written, "");
  }
});

test("the aggregate keeps its exact check name", () => {
  // The aggregate is meant to be a required check: renaming the job would leave every PR waiting for it.
  assert.equal(verdict.name, "Frontend Develop Pass");
});

test("the aggregate accepts successful work or a gate-directed skip only", () => {
  assert.deepEqual(verdict.needs, [
    "changes",
    "quality-and-tests",
    "vitest",
    "vitest-count",
    "build-check",
  ]);
  assert.deepEqual(verdict.steps[0].env, {
    CHANGES: "${{ needs.changes.result }}",
    FRONTEND: "${{ needs.changes.outputs.frontend }}",
    QUALITY: "${{ needs.quality-and-tests.result }}",
    VITEST: "${{ needs.vitest.result }}",
    COUNT: "${{ needs.vitest-count.result }}",
    BUILD: "${{ needs.build-check.result }}",
  });
  const ok = ["success", "true", "success", "success", "success", "success"];
  const skip = ["success", "false", "skipped", "skipped", "skipped", "skipped"];
  const cases = [
    [...ok, 0],
    [...skip, 0],
  ];
  // Any one worker that did not succeed fails the gate, the shard count included.
  for (let i = 2; i < ok.length; i++) {
    for (const result of ["failure", "cancelled", "skipped"])
      cases.push([...ok.with(i, result), 1]);
    cases.push([...skip.with(i, "success"), 1]);
  }
  cases.push(
    [...ok.with(0, "failure"), 1],
    [...skip.with(0, "cancelled"), 1],
    [...ok.with(1, "false"), 1],
  );
  for (const [
    changes,
    frontend,
    quality,
    vitest,
    count,
    build,
    expected,
  ] of cases) {
    const result = spawnSync("bash", ["-c", verdict.steps[0].run], {
      encoding: "utf8",
      env: {
        ...process.env,
        CHANGES: changes,
        FRONTEND: frontend,
        QUALITY: quality,
        VITEST: vitest,
        COUNT: count,
        BUILD: build,
      },
    });
    assert.equal(
      result.status,
      expected,
      `${[changes, frontend, quality, vitest, count, build]}: ${result.stdout}`,
    );
  }
});

test("the suite runs once, in shards, with coverage only off pull requests and merge groups", () => {
  const vitest = jobs.vitest;
  assert.equal(
    jobs["quality-and-tests"].steps.some((step) =>
      /vitest |test:run/.test(step.run ?? ""),
    ),
    false,
  );
  assert.deepEqual(vitest.strategy, {
    "fail-fast": false,
    matrix: { shard: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12] },
  });
  const run = vitest.steps.find((step) => step.name === "Run Vitest shard");
  assert.equal(run.env.SHARD, "${{ matrix.shard }}/${{ strategy.job-total }}");
  assert.equal(
    run.env.COVERAGE,
    "${{ github.event_name != 'pull_request' && github.event_name != 'merge_group' }}",
  );
  assert.equal(run.env.CI_VITEST_INVENTORY, "ci-vitest/inventory.json");
  assert.match(
    run.run,
    /vitest list --filesOnly --json=ci-vitest\/discovery\.json/,
  );
  assert.match(run.run, /--shard="\$SHARD"/);
  assert.match(run.run, /--reporter=\.\/scripts\/ci-vitest-shards\.mjs/);
  // The coverage path tolerates vitest's exit code (the coverage RPC timeout); the other path must not.
  const [coverageBranch, strictBranch] = run.run.split(/^\s*else\s*$/m);
  assert.match(coverageBranch, /--coverage .*\|\| echo "::warning::/);
  assert.match(coverageBranch, /test -s coverage\/lcov\.info/);
  assert.doesNotMatch(strictBranch, /\|\||--coverage/);
  const upload = vitest.steps.find(
    (step) => step.name === "Upload the shard's test inventory",
  );
  assert.equal(upload.if, "${{ !cancelled() }}");
  assert.equal(upload.with.name, "vitest-inventory-${{ matrix.shard }}-a${{ github.run_attempt }}");
  assert.equal(upload.with.overwrite, true);
  const count = jobs["vitest-count"];
  assert.equal(count.name, "Vitest shard count");
  assert.deepEqual(count.needs, ["changes", "vitest"]);
  const download = count.steps.find((step) =>
    step.uses?.startsWith("actions/download-artifact@"),
  );
  assert.equal(download.with.pattern, "vitest-inventory-*");
  const named = (name) => count.steps.find((step) => step.name === name);
  assert.match(
    named("Every discovered test file ran in exactly one shard").run,
    /ci-vitest-shards\.mjs check "\$RUNNER_TEMP"\/vitest\/vitest-inventory-\*/,
  );
  // The file times the shards split by, refreshed from this artifact.
  assert.match(
    named("Record each test file's time").run,
    /ci-vitest-shards\.mjs durations "\$RUNNER_TEMP\/vitest-durations\.json" "\$RUNNER_TEMP"\/vitest\/vitest-inventory-\*/,
  );
  const durations = count.steps.at(-1);
  assert.match(durations.uses, /^actions\/upload-artifact@[0-9a-f]{40}$/);
  assert.equal(durations.with.name, "vitest-durations");
  assert.equal(durations.with.path, "${{ runner.temp }}/vitest-durations.json");
});

test("only a push to dev saves the yarn cache; every other job restores it without saving", () => {
  for (const name of ["frontend-develop.yml", "api-contracts.yml"]) {
    const steps = Object.values(
      parse(
        readFileSync(
          new URL(`../../.github/workflows/${name}`, import.meta.url),
          "utf8",
        ),
      ).jobs,
    ).flatMap((job) => job.steps ?? []);
    for (const step of steps.filter((step) =>
      step.uses?.startsWith("actions/setup-node@"),
    )) {
      assert.equal(
        step.with?.cache,
        undefined,
        `${name}: ${step.name} must not use setup-node's saving cache`,
      );
    }
    assert.equal(
      steps.filter((step) => step.uses?.startsWith("actions/cache@")).length,
      0,
      name,
    );
  }
  const saves = Object.entries(jobs).flatMap(([job, { steps = [] }]) =>
    steps
      .filter((step) => step.uses?.startsWith("actions/cache/save@"))
      .map((step) => [job, step]),
  );
  assert.deepEqual(
    saves.map(([job]) => job),
    ["build-check"],
  );
  const [[, save]] = saves;
  assert.equal(
    save.if,
    "github.event_name == 'push' && github.ref == 'refs/heads/dev' && steps.node.outputs.cache-hit != 'true'",
  );
  assert.deepEqual(save.with, {
    path: "${{ steps.node.outputs.cache-dir }}",
    key: "${{ steps.node.outputs.cache-key }}",
  });
  assert.equal(
    jobs["build-check"].steps.find((step) => step.id === "node").uses,
    "./.github/actions/setup-frontend-node",
  );

  const action = parse(
    readFileSync(
      new URL(
        "../../.github/actions/setup-frontend-node/action.yml",
        import.meta.url,
      ),
      "utf8",
    ),
  );
  const steps = action.runs.steps;
  assert.equal(
    steps.some((step) => /^actions\/cache(\/save)?@/.test(step.uses ?? "")),
    false,
  );
  assert.equal(steps[0].with.cache, undefined);
  // setup-node's own key and path, so the entries are shared with jobs that still use its cache.
  assert.match(
    steps[1].run,
    /key=node-cache-\$RUNNER_OS-\$\(node -p process\.arch\)-yarn-\$LOCK_HASH/,
  );
  assert.match(steps[1].run, /dir=\$\(yarn cache dir\)/);
  assert.equal(steps[1]["working-directory"], "frontend");
  assert.equal(
    steps[1].env.LOCK_HASH,
    "${{ hashFiles('frontend/yarn.lock') }}",
  );
  assert.match(steps[2].uses, /^actions\/cache\/restore@[0-9a-f]{40}$/);
});
