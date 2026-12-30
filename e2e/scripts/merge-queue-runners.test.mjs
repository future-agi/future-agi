import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { parse } from "yaml";
import {
  contexts,
  evaluate,
  HOSTED,
  inner,
  OFF_POOL,
  OPT_IN,
  optedIn,
  POOL,
  poolSaysPaid,
  SELECTION,
  STEP_HOSTED,
  STEP_PAID,
  UPSTREAM,
  wantsOffPool,
} from "./queue-runner-test-helpers.mjs";

const root = new URL("../../", import.meta.url);
const read = (file) => readFileSync(new URL(file, root), "utf8");
const workflowFile = (name) => `.github/workflows/${name}.yml`;
// Each of these has its own queue-pool job. The queue wrapper reads the answer
// of the backend-ci it calls; skills-e2e-journeys is called from E2E CI.
const POOL_WORKFLOWS = ["backend-ci", "e2e-ci", "python-types"];
const WORKFLOWS = [
  "backend-queue-ci",
  ...POOL_WORKFLOWS,
  "skills-e2e-journeys",
];
// The wrapper's only moved job reads the called workflow's output, not a job of its own.
const WRAPPER_POOL = "(needs.backend.outputs.pool == 'blacksmith')";
const MQ_FAST_GUARD =
  "github.event_name == 'merge_group' && " +
  "github.repository == 'future-agi/future-agi' && " +
  "vars.MQ_FAST_RUNNER == 'gce' && " +
  "'[\"self-hosted\", \"fagi-mq-fast\"]'";
const MQ_FAST_HOSTED = `\${{ fromJSON(${MQ_FAST_GUARD} || '"ubuntu-latest"') }}`;
const MQ_FAST_JOBS = new Set([
  "backend-queue-ci/route",
  "backend-queue-ci/backend-tests",
  "backend-ci/policy-self-test",
  "backend-ci/changes",
  "backend-ci/update-safety",
  "backend-ci/plan",
  "backend-ci/gce",
  "backend-ci/gce-result",
  "backend-ci/gce-records",
  "backend-ci/collection",
  "backend-ci/terminal-parity",
  "backend-ci/backend-tests",
  "e2e-ci/queue-forks",
  "e2e-ci/changes",
  "e2e-ci/skills-receipts",
  "e2e-ci/report",
  "e2e-ci/db-reuse",
  "e2e-ci/e2e-tests",
  "python-types/changes",
  "python-types/mypy-baseline",
  "python-types/python-types-pass",
]);
const CHECKOUT = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262";
const FORK_CHECK = ".github/scripts/merge_group_forks.py";
const FORK_CHECK_TEST = ".github/scripts/test_merge_group_forks.py";
const needsOf = (job) => (job.needs === undefined ? [] : [].concat(job.needs));
// Jobs that may run on the paid pool, by workflow.
const MOVED = {
  "backend-queue-ci": ["backend-tests"],
  "backend-ci": [
    "policy-self-test",
    "changes",
    "update-safety",
    "plan",
    "test",
    "saml-multiworker",
    "agentic-eval",
    "slim-smoke",
    "code-executor-base-pin",
    "attachment-schema-isolated",
    "trajectdb-scale",
    "collection",
    "terminal-parity",
    "backend-tests",
  ],
  "e2e-ci": [
    "changes",
    "skill-packages",
    "lock-wheels",
    "e2e-images-frontend",
    "skills-receipts",
    "report",
    "db-reuse",
    "e2e-tests",
  ],
  "python-types": ["changes", "mypy-baseline", "python-types-pass"],
};
// Kept on their hosted label, with the reason. The private ones resolve
// *ee_checkout, which passes the private package token: even a step that would
// be skipped in a merge group makes its whole job ineligible. The Docker E2E
// jobs relocate Docker's data-root before their builds, and that relocation is
// unverified on the Blacksmith 4-vCPU disk layout until a trusted disk canary.
// e2e-images-frontend skips disk relocation (frontend builds use < 5 GB), so
// it is eligible for the Blacksmith pool above.
const KEPT_HOSTED = {
  "backend-ci/migrated-database": "private package token",
  "backend-ci/extended-overlay": "private package token",
  "e2e-ci/e2e":
    "Docker data-root relocation unverified on the 4-vCPU disk layout",
  "e2e-ci/skills":
    "Docker data-root relocation unverified on the 4-vCPU disk layout",
  "e2e-ci/campaign-executor":
    "Docker data-root relocation unverified on the 4-vCPU disk layout",
  "e2e-ci/error-feed":
    "Docker data-root relocation unverified on the 4-vCPU disk layout",
  "e2e-ci/error-feed-db-control":
    "Docker data-root relocation unverified on the 4-vCPU disk layout",
  "e2e-ci/e2e-images":
    "Docker data-root relocation unverified on the 4-vCPU disk layout",
  // A GCE shard's hosted rerun: the test job's own steps (its *ee_checkout too).
  "backend-ci/gce-rerun": "private package token",
};
// Kept hosted, yet listing queue-pool among their needs: the GCE rerun runs the
// shard steps, whose off-pool guard reads queue-pool's and shard-runner's
// outputs (both skipped there), never to pick its own label.
const GUARD_READS_POOL = new Set(["backend-ci/gce-rerun"]);
// Jobs whose condition used GitHub's implicit success(). Once queue-pool sits
// among their ancestors (skipped on every run without the opt-in) that would
// skip them, so they name !cancelled() and each other need's success instead.
const EXPLICIT_SUCCESS = {
  "backend-ci": [
    "policy-self-test",
    "changes",
    "update-safety",
    "plan",
    "saml-multiworker",
    "trajectdb-scale",
    "migrated-database",
    "agentic-eval",
    "extended-overlay",
    "slim-smoke",
    "code-executor-base-pin",
  ],
  "e2e-ci": [
    "changes",
    "skill-packages",
    "lock-wheels",
    "campaign-executor",
    "skills-journeys",
    "error-feed",
    "error-feed-db-control",
  ],
  "python-types": ["changes", "mypy-baseline"],
};
// The only conditions that still run a job below a skipped or failed ancestor:
// !cancelled() as the whole condition or its leftmost && term, or always().
// success() alone would still skip it and failure() would run it only on a
// failure, so neither is accepted, including as a later && term
// (`!cancelled() && success()` re-applies success() over every ancestor).
const SURVIVES_SKIPPED =
  /^(?:\$\{\{ (?:!cancelled\(\)(?: && (?![\s\S]*\b(?:success|failure)\(\))[\s\S]+)?|always\(\)) \}\}|always\(\))$/;
// E2E CI's merge-group fork answer for the read-only registry cache login. Like
// queue-pool it is skipped outside merge groups, so no condition names its result.
const FORK_SIGNAL_JOB = "queue-forks";
const FORK_SIGNAL_IF = `\${{ !cancelled() && github.event_name == 'merge_group' && github.repository == '${UPSTREAM}' }}`;
// forks=false only on the fork check's proof (its pool=blacksmith answer).
const FORKS_OUTPUT =
  "${{ steps.forks.outputs.pool == 'blacksmith' && 'false' || 'true' }}";
// Today's same-repository pull request, push, nightly and dispatch logins, plus
// a merge group proved fork-free. Never a fork pull request.
const CACHE_LOGIN = [
  "(github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository)",
  "|| (github.event_name == 'merge_group' && needs.queue-forks.outputs.forks == 'false')",
  "|| github.event_name == 'push' || github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'",
].join(" ");
const PRIVATE_CONFIG = "${{ runner.temp }}/ghcr-ro";
// The jobs that build each image once per run and hand it to the legs. They
// are optional: a leg that cannot load an image builds its own, so no
// condition reads their results. IMAGES_JOB holds the images every leg loads
// (the services and both backend variants) and its result tells a leg whether
// the run built any; FRONTEND_IMAGE_JOB builds the single shared frontend image
// so backend-only legs like error-feed-db-control do not wait for it.
const IMAGES_JOB = "e2e-images";
const FRONTEND_IMAGE_JOB = "e2e-images-frontend";
// The image jobs each leg waits for, and no others.
const LEG_IMAGE_JOBS = {
  e2e: [IMAGES_JOB, FRONTEND_IMAGE_JOB],
  skills: [IMAGES_JOB, FRONTEND_IMAGE_JOB],
  "campaign-executor": [IMAGES_JOB, FRONTEND_IMAGE_JOB],
  "error-feed": [IMAGES_JOB, FRONTEND_IMAGE_JOB],
  "error-feed-db-control": [IMAGES_JOB],
};
const IMAGE_JOBS = new Set([
  IMAGES_JOB,
  ...Object.values(LEG_IMAGE_JOBS).flat(),
]);
// Each image-building E2E job and its bake step, the only step after the login that reads the config.
const CACHE_LOGIN_JOBS = {
  ...Object.fromEntries(
    [...IMAGE_JOBS].map((id) => [
      id,
      "Build the image once and save it for the legs",
    ]),
  ),
  e2e: "Build the stack images from PR code",
  skills: "Build the stack images from PR code",
  "campaign-executor": "Build the stack images from PR code",
  "error-feed": "Build the five profile images from the tested commit",
  "error-feed-db-control": "Build the backend image the Error Feed legs run",
};
// Every first job of a called workflow, since it inherits the calling job's ancestors.
const assertCalledRootsSurvive = (uses, label) => {
  const called = parse(read(uses.replace(/^\.\//, ""))).jobs;
  for (const [calledId, job] of Object.entries(called))
    if (needsOf(job).length === 0)
      assert.match(
        String(job.if ?? ""),
        SURVIVES_SKIPPED,
        `${label}: ${uses}/${calledId}`,
      );
};

test("every queue workflow asks one hosted job, run from the target branch, whether the candidate may use the paid pool", () => {
  const reference = parse(read(workflowFile("backend-ci"))).jobs["queue-pool"];
  for (const name of POOL_WORKFLOWS) {
    const job = parse(read(workflowFile(name))).jobs["queue-pool"];
    assert.ok(job, `${name}: queue-pool`);
    // Only under the opt-in, so a skipped pool job (no output) means hosted.
    assert.equal(job.if, OPT_IN, name);
    for (const ctx of contexts()) {
      assert.equal(
        evaluate(inner(job.if), ctx),
        optedIn(ctx),
        `${name}: ${JSON.stringify(ctx)}`,
      );
      assert.equal(
        evaluate(inner(job.if), { ...ctx, cancelled: () => true }),
        false,
        `${name}: cancelled`,
      );
    }
    // Survives a skipped ancestor of a calling job (backend-queue-ci's route).
    assert.match(job.if, SURVIVES_SKIPPED, name);
    assert.equal(job["runs-on"], "ubuntu-latest", name);
    assert.equal(job["timeout-minutes"], 5, name);
    // A lost runner or the job timeout leaves no answer (hosted) and does not
    // fail the workflow, so it cannot turn a required aggregate red.
    assert.equal(job["continue-on-error"], true, name);
    assert.equal(job.needs, undefined, name);
    assert.deepEqual(
      job.permissions,
      { contents: "read", "pull-requests": "read" },
      name,
    );
    assert.deepEqual(
      job.outputs,
      { pool: "${{ steps.pool.outputs.pool }}" },
      name,
    );
    assert.equal(job.steps.length, 2, name);
    const [checkout, check] = job.steps;
    // The landed target branch, never the candidate: under HEADGREEN base_sha
    // can be an unlanded entry ahead, and head_sha is the candidate itself.
    assert.equal(checkout.uses, CHECKOUT, name);
    // A failed or slow step answers hosted instead of failing the job, which
    // would fail the called backend-ci and so the queue wrapper's required check.
    for (const step of [checkout, check]) {
      assert.equal(step["continue-on-error"], true, name);
      assert.equal(step["timeout-minutes"], 2, name);
    }
    assert.deepEqual(
      checkout.with,
      {
        ref: "${{ github.event.merge_group.base_ref }}",
        "persist-credentials": false,
        "sparse-checkout": ".github/scripts",
      },
      name,
    );
    assert.doesNotMatch(
      JSON.stringify(job),
      /base_sha|head_sha|github\.sha|secrets/,
      name,
    );
    assert.equal(check.id, "pool", name);
    assert.deepEqual(check.env, { GH_TOKEN: "${{ github.token }}" }, name);
    assert.ok(check.run.includes(`python3 -I ${FORK_CHECK}\n`), name);
    assert.deepEqual(job, reference, `${name}: the same job as backend-ci's`);
  }
  // The script gives up (and answers hosted itself) before the step timeout,
  // with room for one last request.
  const script = read(FORK_CHECK);
  const constant = (name) =>
    Number(new RegExp(`^${name} = (\\d+)$`, "m").exec(script)[1]);
  assert.ok(
    constant("DEADLINE") + constant("REQUEST_SECONDS") <
      reference.steps[1]["timeout-minutes"] * 60,
  );
  assert.ok(
    reference.steps.reduce((sum, step) => sum + step["timeout-minutes"], 0) <
      reference["timeout-minutes"],
  );
  // The queue wrapper starts no fork check of its own: it reads backend-ci's.
  const wrapper = parse(read(workflowFile("backend-queue-ci")));
  assert.equal(wrapper.jobs["queue-pool"], undefined);
  assert.deepEqual(
    parse(read(workflowFile("backend-ci"))).on.workflow_call.outputs.pool.value,
    "${{ jobs.queue-pool.outputs.pool }}",
  );
  // A target branch without the script yet answers hosted.
  const run = reference.steps[1].run;
  const dir = mkdtempSync(path.join(tmpdir(), "queue-pool-"));
  try {
    const output = path.join(dir, "output");
    writeFileSync(output, "");
    const result = spawnSync(
      "bash",
      ["--noprofile", "--norc", "-eo", "pipefail", "-c", run],
      {
        cwd: dir,
        encoding: "utf8",
        env: { PATH: process.env.PATH, GITHUB_OUTPUT: output },
      },
    );
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, "utf8"), "pool=hosted\n");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
  // Each calling job grants exactly what the called workflows ask for (a job
  // asking for more than its caller grants fails the whole run at startup);
  // the pull request read stays on those jobs, not on the caller's workflow.
  const requested = (file) => {
    const workflow = parse(read(file));
    const scopes = {};
    const add = (permissions) => {
      for (const [scope, level] of Object.entries(permissions ?? {}))
        if (scopes[scope] !== "write") scopes[scope] = level;
    };
    add(workflow.permissions);
    for (const job of Object.values(workflow.jobs)) {
      assert.equal(typeof (job.permissions ?? {}), "object", file);
      add(job.permissions);
      if (job.uses) add(requested(job.uses.replace(/^\.\//, "")));
    }
    return scopes;
  };
  for (const [caller, id] of [
    ["backend-queue-ci", "backend"],
    ["retarget-proof", "retarget-backend"],
    ["retarget-proof", "retarget-e2e"],
  ]) {
    const workflow = parse(read(workflowFile(caller)));
    const job = workflow.jobs[id];
    assert.equal(workflow.permissions["pull-requests"], undefined, caller);
    const asked = requested(job.uses.replace(/^\.\//, ""));
    assert.equal(asked["pull-requests"], "read", `${caller}/${id}`);
    assert.deepEqual(job.permissions, asked, `${caller}/${id}`);
  }
});

test("the fork check passes its own tests, and both test runners start them", () => {
  execFileSync(
    "python3",
    ["-I", "-B", fileURLToPath(new URL(FORK_CHECK_TEST, root))],
    { stdio: "inherit" },
  );
  const policy = parse(read(workflowFile("backend-ci"))).jobs[
    "policy-self-test"
  ];
  assert.ok(
    policy.steps.some((step) => step.run === `python3 -I ${FORK_CHECK_TEST}`),
  );
  const harness = parse(read(workflowFile("e2e-harness-selftest")));
  for (const trigger of ["pull_request", "push"])
    for (const file of [
      FORK_CHECK,
      FORK_CHECK_TEST,
      workflowFile("retarget-proof"),
    ])
      assert.ok(
        harness.on[trigger].paths.includes(file),
        `${trigger}: ${file}`,
      );
});

test("a skipped or failed queue-pool never skips a job", () => {
  for (const name of POOL_WORKFLOWS) {
    const text = read(workflowFile(name));
    // No verdict reads the pool job's result: it picks runners only.
    // Dotted, bracketed (either quote) and jq-path forms of the pool job's result.
    assert.doesNotMatch(
      text,
      /needs\.queue-pool\.result|\[\s*['"]queue-pool['"]\s*\]|\.\s*"queue-pool"/,
      name,
    );
    const { jobs } = parse(text);
    // Every job with queue-pool among its ancestors.
    const below = new Set(["queue-pool"]);
    for (let grew = true; grew; ) {
      grew = false;
      for (const [id, job] of Object.entries(jobs))
        if (!below.has(id) && needsOf(job).some((need) => below.has(need))) {
          below.add(id);
          grew = true;
        }
    }
    below.delete("queue-pool");
    for (const id of below) {
      const condition = String(jobs[id].if ?? "");
      // !cancelled() or always() turns off the implicit success() over every
      // ancestor; a condition that never names queue-pool cannot depend on its result.
      assert.match(condition, SURVIVES_SKIPPED, `${name}/${id}: ${condition}`);
      assert.doesNotMatch(condition, /queue-pool/, `${name}/${id}`);
      // A called workflow's first jobs inherit the calling job's ancestors.
      if (jobs[id].uses)
        assertCalledRootsSurvive(jobs[id].uses, `${name}/${id}`);
    }
    for (const id of EXPLICIT_SUCCESS[name] ?? []) {
      const condition = jobs[id].if;
      assert.ok(
        condition.startsWith("${{ !cancelled()"),
        `${name}/${id}: ${condition}`,
      );
      for (const need of needsOf(jobs[id]).filter(
        (need) =>
          need !== "queue-pool" &&
          need !== FORK_SIGNAL_JOB &&
          !IMAGE_JOBS.has(need),
      ))
        assert.ok(
          condition.includes(`needs.${need}.result == 'success'`),
          `${name}/${id}: ${need}`,
        );
    }
  }
  // The same for E2E CI's fork answer, skipped on every run but a merge group:
  // no verdict reads its result, and every job below it survives it skipped.
  {
    const text = read(workflowFile("e2e-ci"));
    assert.doesNotMatch(
      text,
      /needs\.queue-forks\.result|\[\s*['"]queue-forks['"]\s*\]|\.\s*"queue-forks"/,
    );
    const { jobs } = parse(text);
    const below = new Set([FORK_SIGNAL_JOB]);
    for (let grew = true; grew; ) {
      grew = false;
      for (const [id, job] of Object.entries(jobs))
        if (!below.has(id) && needsOf(job).some((need) => below.has(need))) {
          below.add(id);
          grew = true;
        }
    }
    below.delete(FORK_SIGNAL_JOB);
    assert.deepEqual(
      [...Object.keys(CACHE_LOGIN_JOBS)].filter((id) => !below.has(id)),
      [],
    );
    for (const id of below) {
      const condition = String(jobs[id].if ?? "");
      assert.match(condition, SURVIVES_SKIPPED, `e2e-ci/${id}: ${condition}`);
      assert.doesNotMatch(condition, /queue-forks/, `e2e-ci/${id}`);
    }
    // Only the four image-building jobs and skills-journeys wait for it.
    assert.deepEqual(
      Object.keys(jobs)
        .filter((id) => needsOf(jobs[id]).includes(FORK_SIGNAL_JOB))
        .sort(),
      [...Object.keys(CACHE_LOGIN_JOBS), "skills-journeys"].sort(),
    );
  }
  // The queue wrapper's backend call sits below route (skipped unless the GCE
  // switch is on): backend-ci's first jobs (queue-pool, shard-runner) must
  // survive that skipped ancestor, or Blacksmith routing silently turns off.
  const wrapper = parse(read(workflowFile("backend-queue-ci"))).jobs;
  const calls = Object.entries(wrapper).filter(
    ([, job]) => job.uses && needsOf(job).length > 0,
  );
  assert.deepEqual(
    calls.map(([id]) => id),
    ["backend"],
  );
  for (const [id, job] of calls) {
    assert.match(
      String(job.if ?? ""),
      SURVIVES_SKIPPED,
      `backend-queue-ci/${id}`,
    );
    assertCalledRootsSurvive(job.uses, `backend-queue-ci/${id}`);
  }
  // Two independent jobs keep their exact old outcome (implicit success over changes, plus the plan flag).
  const backend = parse(read(workflowFile("backend-ci"))).jobs;
  for (const id of ["plan", "slim-smoke"]) {
    for (const changes of ["success", "failure", "cancelled", "skipped"])
      for (const pool of ["success", "failure", "skipped"])
        for (const flag of ["true", "false", ""])
          for (const cancelled of [false, true]) {
            const ctx = {
              cancelled: () => cancelled,
              needs: {
                changes: { result: changes, outputs: { backend: flag } },
                "queue-pool": { result: pool, outputs: { pool: "" } },
              },
            };
            assert.equal(
              evaluate(inner(backend[id].if), ctx),
              !cancelled && changes === "success" && flag === "true",
              `${id}: ${JSON.stringify(ctx)}`,
            );
          }
  }
});

test("all eligible backend, E2E and Python types queue jobs use the selected pool", () => {
  const harness = parse(read(workflowFile("e2e-harness-selftest")));
  const callerTargets = {
    "backend-queue-ci/backend": "backend-ci",
    "e2e-ci/skills-journeys": "skills-e2e-journeys",
  };
  const hostedOnlyWhen = {
    "backend-ci/shard-runner":
      "${{ !cancelled() && github.event_name == 'merge_group' && github.repository == 'future-agi/future-agi' && vars.BACKEND_QUEUE_RUNNER == 'blacksmith-overflow' }}",
    "backend-ci/timings":
      "${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/dev' }}",
    "backend-ci/contract-drift":
      "${{ !cancelled() && github.workflow == 'Backend CI' && github.event_name == 'push' && github.ref == 'refs/heads/dev' && needs.test.result != 'skipped' }}",
    "backend-ci/released-migrations-dev":
      "${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/dev' }}",
    // The release gate's forced full run only (release-images.yml backend_tests), never a merge group.
    "backend-ci/certification": "${{ !cancelled() && inputs.scope == 'full' }}",
    // Log mode for coverage-based selection: pull requests only, never a merge group.
    "backend-ci/impact-log":
      "${{ !cancelled() && github.event_name == 'pull_request' && vars.BACKEND_IMPACT_MODE == 'log' && github.workflow == 'Backend CI' && github.base_ref == 'dev' && github.event.pull_request.head.repo.full_name == github.repository && needs.changes.outputs.backend == 'true' && (needs.test.result == 'success' || needs.test.result == 'failure') }}",
    // The GCE route (BACKEND_QUEUE_RUNNER gce or overflow, never a Blacksmith
    // value): the dispatcher, its read-only watchdog and the result reader
    // stay on hosted runners.
    "backend-queue-ci/route":
      "(vars.BACKEND_QUEUE_RUNNER == 'gce' || vars.BACKEND_QUEUE_RUNNER == 'overflow') && github.repository == 'future-agi/future-agi' && github.event.merge_group.base_ref == 'refs/heads/dev'",
    "backend-ci/gce":
      "${{ !cancelled() && needs.changes.result == 'success' && needs.plan.result == 'success' && needs.changes.outputs.backend == 'true' && inputs.shard_runner == 'gce' && github.event_name == 'merge_group' && github.repository == 'future-agi/future-agi' && (github.event.merge_group.base_ref == 'refs/heads/dev' || github.event.merge_group.base_ref == 'refs/heads/main') }}",
    "backend-ci/gce-result":
      "${{ !cancelled() && needs.gce.result == 'success' && needs.gce.outputs.run_id != '' }}",
    // Pool leg only: the one cross-run read (actions: read), copying the GCE
    // run's records into this run so collection keeps its default permissions.
    "backend-ci/gce-records":
      "${{ !cancelled() && needs.gce.result == 'success' && needs.gce.outputs.leg == 'gce' && needs.gce.outputs.run_id != '' && inputs.shard_runner == 'gce' && github.event_name == 'merge_group' }}",
    "backend-ci/candidate-receipt":
      "${{ !cancelled() && github.event_name == 'pull_request' && needs.backend-tests.result == 'success' && needs.changes.outputs.backend == 'true' }}",
    "e2e-ci/candidate-receipt":
      "${{ !cancelled() && github.event_name == 'pull_request' && needs.e2e-tests.result == 'success' && needs.changes.outputs.any == 'true' }}",
    // The cache login's fork answer: every merge group, never under the plain opt-in.
    [`e2e-ci/${FORK_SIGNAL_JOB}`]: FORK_SIGNAL_IF,
  };
  const pinnedUbuntu = new Set([
    "backend-ci/plan",
    "backend-ci/test",
    "backend-ci/saml-multiworker",
    "backend-ci/agentic-eval",
    "backend-ci/attachment-schema-isolated",
    "backend-ci/trajectdb-scale",
  ]);
  // Only the report job's harness install changes its Yarn cache off pool.
  const yarnJobs = new Set(["e2e-ci/report"]);
  const moved = {};
  for (const name of WORKFLOWS) {
    const file = workflowFile(name);
    for (const trigger of ["pull_request", "push"])
      assert.ok(harness.on[trigger].paths.includes(file), file);
    const workflow = parse(read(file)); // Resolve YAML aliases before inspecting env, inputs and steps.
    for (const [id, job] of Object.entries(workflow.jobs)) {
      const key = `${name}/${id}`;
      const permissions = job.permissions ?? workflow.permissions;
      assert.notEqual(permissions, "write-all", key);
      assert.notEqual(permissions?.["id-token"], "write", key);
      assert.equal(job.secrets, undefined, `${key}: no forwarded secrets`);
      const isShard = key === "backend-ci/test";
      let config = JSON.stringify([workflow.env, job]).replace(
        /\bsecrets\.GITHUB_TOKEN(?![\w-])/gi,
        "",
      );
      if (isShard) {
        // Only the existing guard and internal-only checkout (pinned by the shard tests).
        config = config
          .replace("${{ secrets.EE_REPO_READ_TOKEN != '' }}", "")
          .replace("${{ secrets.EE_REPO_READ_TOKEN }}", "");
      }
      const hasPrivateInput =
        /\bsecrets\s*(?:\.\s*[\w-]+|\[)/i.test(config) ||
        [...config.matchAll(/\$\{\{([\s\S]*?)\}\}/g)].some(([, expr]) =>
          /\bsecrets\b/i.test(expr),
        );
      assert.equal(
        hasPrivateInput,
        KEPT_HOSTED[key] === "private package token",
        `${key}: private credential reference`,
      );
      if (job.uses) {
        assert.ok(
          Object.hasOwn(callerTargets, key),
          `${key}: qualify this reusable workflow's runners`,
        );
        assert.equal(
          job.uses,
          `./.github/workflows/${callerTargets[key]}.yml`,
          key,
        );
        continue; // This call schedules no runner; the callee is inspected in the same loop.
      }
      if (id === "queue-pool") continue; // Hosted, checked above.
      const actual = job["runs-on"];
      if (Object.hasOwn(KEPT_HOSTED, key)) {
        assert.equal(
          actual,
          KEPT_HOSTED[key] === "private package token"
            ? HOSTED
            : "ubuntu-latest",
          `${key}: ${KEPT_HOSTED[key]}`,
        );
        assert.ok(
          !needsOf(job).includes("queue-pool") || GUARD_READS_POOL.has(key),
          `${key}: reads no pool choice`,
        );
        for (const step of job.steps.filter((step) =>
          step.uses?.startsWith("actions/setup-node@"),
        ))
          assert.equal(
            step.with.cache,
            "yarn",
            `${key}: the hosted Yarn cache as before`,
          );
        continue;
      }
      if (Object.hasOwn(hostedOnlyWhen, key)) {
        assert.equal(
          job.if,
          hostedOnlyWhen[key],
          `${key}: no job under the plain opt-in`,
        );
        if (MQ_FAST_JOBS.has(key)) {
          assert.equal(actual, MQ_FAST_HOSTED, key);
          assert.deepEqual(
            evaluate(inner(actual), {
              github: { event_name: "merge_group", repository: UPSTREAM },
              vars: { MQ_FAST_RUNNER: "gce" },
            }),
            ["self-hosted", "fagi-mq-fast"],
            key,
          );
          assert.equal(
            evaluate(inner(actual), {
              github: { event_name: "pull_request", repository: UPSTREAM },
              vars: { MQ_FAST_RUNNER: "gce" },
            }),
            "ubuntu-latest",
            key,
          );
          assert.equal(
            evaluate(inner(actual), {
              github: { event_name: "merge_group", repository: UPSTREAM },
              vars: { MQ_FAST_RUNNER: "" },
            }),
            "ubuntu-latest",
            key,
          );
        } else {
          assert.equal(actual, "ubuntu-latest", key);
        }
        continue;
      }
      if (key === "skills-e2e-journeys/worker") {
        // A GitHub-hosted runner by default; only SKILLS_JOURNEY_RUNNER set to
        // 'blacksmith' together with allow_blacksmith == true picks the paid runner.
        assert.equal(
          actual,
          "${{ (vars.SKILLS_JOURNEY_RUNNER == 'blacksmith' && inputs.allow_blacksmith) && 'blacksmith-8vcpu-ubuntu-2404' || 'ubuntu-24.04' }}",
          key,
        );
        continue;
      }
      (moved[name] ??= []).push(id);
      if (key === "backend-queue-ci/backend-tests") {
        // The called backend-ci's queue-pool answer, passed up as its pool output.
        assert.deepEqual(needsOf(job), ["backend"], key);
        assert.equal(
          actual,
          `\${{ fromJSON(${MQ_FAST_GUARD} || (needs.backend.outputs.pool == 'blacksmith' && '"${OFF_POOL}"' || '"ubuntu-latest"')) }}`,
          key,
        );
        for (const ctx of contexts()) {
          const passed = {
            ...ctx,
            needs: {
              backend: {
                outputs: { pool: ctx.needs["queue-pool"].outputs.pool },
              },
            },
          };
          assert.equal(
            evaluate(inner(actual), passed),
            poolSaysPaid(ctx) ? OFF_POOL : "ubuntu-latest",
            `${key}: ${JSON.stringify(ctx)}`,
          );
        }
        continue;
      }
      assert.ok(
        needsOf(job).includes("queue-pool"),
        `${key}: reads the pool choice`,
      );
      const hosted = pinnedUbuntu.has(key) ? HOSTED : "ubuntu-latest";
      const gate = isShard ? SELECTION : POOL;
      if (MQ_FAST_JOBS.has(key)) {
        assert.equal(
          actual,
          `\${{ fromJSON(${MQ_FAST_GUARD} || (needs.queue-pool.outputs.pool == 'blacksmith' && '"${OFF_POOL}"' || '"${hosted}"')) }}`,
          key,
        );
      } else {
        assert.equal(
          actual,
          `\${{ ${gate} && '${OFF_POOL}' || '${hosted}' }}`,
          key,
        );
      }
      let offPoolSeen = false;
      for (const ctx of contexts()) {
        const offPool = isShard ? wantsOffPool(ctx) : poolSaysPaid(ctx);
        // The plain opt-in reaches the paid pool only through queue-pool's answer.
        if (offPool && !isShard)
          assert.ok(optedIn(ctx), `${key}: ${JSON.stringify(ctx)}`);
        assert.equal(
          evaluate(inner(actual), ctx),
          offPool ? OFF_POOL : hosted,
          `${key}: ${JSON.stringify(ctx)}`,
        );
        // A skipped pool job (no output) or a hosted answer keeps the old label.
        if (optedIn(ctx) && !poolSaysPaid(ctx))
          assert.equal(evaluate(inner(actual), ctx), hosted, key);
        offPoolSeen ||= offPool;
      }
      assert.ok(offPoolSeen, key);
      // A step setting gives its paid value exactly when this job's runs-on picks
      // the paid label, so a candidate answered hosted keeps the old settings.
      const followsRunsOn = (setting, paid, old) => {
        assert.ok(!isShard, key);
        for (const ctx of contexts())
          assert.equal(
            evaluate(inner(setting), ctx),
            evaluate(inner(actual), ctx) === OFF_POOL ? paid : old,
            `${key}: ${JSON.stringify(ctx)}`,
          );
      };
      for (const step of job.steps) {
        if (step.uses?.startsWith("actions/setup-node@")) {
          const expected = yarnJobs.has(key)
            ? `\${{ ${STEP_HOSTED} && 'yarn' || '' }}`
            : undefined;
          assert.equal(step.with?.cache, expected, key);
          if (expected) followsRunsOn(expected, "", "yarn");
        }
        // Queue-ref cache writes may retain the Temporal archive and lock wheels:
        // the producers verify their bytes against pinned hashes before distributing them.
        if (step.uses?.startsWith("actions/cache@")) {
          const paths = {
            "backend-ci/plan": ["temporal-archive", "lock-wheels-cache"],
            "e2e-ci/lock-wheels": ["lock-wheels-cache"],
          };
          assert.ok(
            paths[key]?.some(
              (path) => step.with.path === `\${{ runner.temp }}/${path}`,
            ),
            `${key}: unexpected writable cache`,
          );
        }
        assert.ok(
          !step.uses?.startsWith("actions/cache/save@"),
          `${key}: no cache save off pool`,
        );
        if (step.uses === "./.github/actions/backend-test-packages") {
          assert.equal(
            step.with?.["cache-key-prefix"],
            `\${{ ${STEP_PAID} && 'mq-bs-' || '' }}`,
            key,
          );
          followsRunsOn(step.with["cache-key-prefix"], "mq-bs-", "");
        }
        if (step.uses?.startsWith("astral-sh/setup-uv@")) {
          // This E2E job already skips this cache on either pool.
          const neverCached = key === "e2e-ci/skill-packages";
          assert.equal(
            step.with?.["enable-cache"],
            neverCached ? false : `\${{ ${STEP_HOSTED} }}`,
            key,
          );
          if (!neverCached)
            followsRunsOn(step.with["enable-cache"], false, true);
        }
        if (
          !isShard &&
          step.uses?.startsWith("actions/checkout@") &&
          step.if !== "github.event_name == 'pull_request'"
        ) {
          const persist = step.with?.["persist-credentials"];
          assert.ok(
            persist === false || persist === `\${{ ${STEP_HOSTED} }}`,
            `${key}: off-pool checkout must not persist credentials`,
          );
          if (persist !== false) followsRunsOn(persist, false, true);
        }
      }
    }
  }
  assert.deepEqual(moved, MOVED);
});

test("E2E CI asks the fork check on every merge group, and any doubt answers forks=true", () => {
  const { jobs } = parse(read(workflowFile("e2e-ci")));
  const job = jobs[FORK_SIGNAL_JOB];
  const pool = jobs["queue-pool"];
  assert.equal(job.name, "Queue fork check");
  // Every merge group here, whatever BACKEND_QUEUE_RUNNER says; never a pull request or push.
  assert.equal(job.if, FORK_SIGNAL_IF);
  assert.match(job.if, SURVIVES_SKIPPED);
  for (const event_name of [
    "merge_group",
    "pull_request",
    "push",
    "workflow_dispatch",
    "schedule",
  ])
    for (const repository of [UPSTREAM, "someone/future-agi"])
      for (const cancelled of [false, true])
        assert.equal(
          evaluate(inner(job.if), {
            github: { event_name, repository },
            cancelled: () => cancelled,
          }),
          !cancelled && event_name === "merge_group" && repository === UPSTREAM,
          `${event_name} ${repository} ${cancelled}`,
        );
  // Hosted by default (or fast merge-queue pool when MQ_FAST_RUNNER=='gce'),
  // failing soft and asking for no more than queue-pool does.
  assert.equal(job["runs-on"], MQ_FAST_HOSTED);
  assert.equal(job["timeout-minutes"], pool["timeout-minutes"]);
  assert.equal(job["continue-on-error"], true);
  assert.equal(job.needs, undefined);
  assert.deepEqual(job.permissions, {
    contents: "read",
    "pull-requests": "read",
  });
  assert.deepEqual(job.outputs, { forks: FORKS_OUTPUT });
  // The same checkout of the landed target branch and the same unweakened fork check.
  assert.equal(job.steps.length, 2);
  assert.deepEqual(job.steps[0], pool.steps[0]);
  const check = job.steps[1];
  assert.equal(check.id, "forks");
  for (const key of ["continue-on-error", "timeout-minutes", "env", "run"])
    assert.deepEqual(check[key], pool.steps[1][key], key);
  assert.ok(check.run.includes(`python3 -I ${FORK_CHECK}\n`));
  // forks=false only on the check's proof; no output (a failed, killed or
  // skipped step) and every hosted answer read forks=true.
  const forksFor = (outputs) =>
    evaluate(inner(FORKS_OUTPUT), { steps: { forks: { outputs } } });
  assert.equal(forksFor({ pool: "blacksmith" }), "false");
  for (const outputs of [
    {},
    { pool: "" },
    { pool: "hosted" },
    { pool: "unknown" },
  ])
    assert.equal(forksFor(outputs), "true", JSON.stringify(outputs));
  // The error paths write pool=hosted, so forks=true: a target branch without
  // the script, and the script itself when it cannot establish the facts
  // (no event file, or no API token; neither reaches the network).
  const dir = mkdtempSync(path.join(tmpdir(), "queue-forks-"));
  try {
    const output = path.join(dir, "output");
    const event = path.join(dir, "event.json");
    const head = "b".repeat(40);
    writeFileSync(
      event,
      JSON.stringify({
        merge_group: {
          base_sha: "a".repeat(40),
          head_sha: head,
          base_ref: "refs/heads/dev",
          head_ref: `refs/heads/gh-readonly-queue/dev/pr-1-${head}`,
        },
      }),
    );
    const empty = path.join(dir, "empty");
    mkdirSync(empty);
    const group = {
      GITHUB_EVENT_NAME: "merge_group",
      GITHUB_REPOSITORY: UPSTREAM,
    };
    for (const [cwd, env] of [
      [empty, {}],
      [fileURLToPath(root), group],
      [fileURLToPath(root), { ...group, GITHUB_EVENT_PATH: event }],
    ]) {
      writeFileSync(output, "");
      const result = spawnSync(
        "bash",
        ["--noprofile", "--norc", "-eo", "pipefail", "-c", check.run],
        {
          cwd,
          encoding: "utf8",
          env: { PATH: process.env.PATH, GITHUB_OUTPUT: output, ...env },
        },
      );
      assert.equal(result.status, 0, result.stderr);
      const written = readFileSync(output, "utf8");
      assert.equal(written, "pool=hosted\n", JSON.stringify(env));
      assert.equal(
        forksFor({ pool: written.trim().split("=")[1] }),
        "true",
        JSON.stringify(env),
      );
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("a fork pull request and a merge group not proved fork-free never log in to the layer cache", () => {
  const text = read(workflowFile("e2e-ci"));
  const workflow = parse(text);
  // Read only: nothing in E2E CI pushes an image or writes a layer cache
  // (e2e-cache.yml, on pushes, is the only writer; docker-bake.hcl is checked
  // in host-update-fallibility.test.mjs), and no job can write packages.
  assert.doesNotMatch(
    text,
    /--push|cache-to|docker push|build-push-action|packages: write/,
  );
  assert.deepEqual(workflow.permissions, { contents: "read" });
  assert.doesNotMatch(
    JSON.stringify(workflow.env),
    /DOCKER_CONFIG|BUILDX_CONFIG/,
  );
  // Only these jobs log in, each once.
  assert.deepEqual(
    Object.keys(workflow.jobs)
      .filter((id) =>
        (workflow.jobs[id].steps ?? []).some((step) =>
          step.uses?.startsWith("docker/login-action@"),
        ),
      )
      .sort(),
    Object.keys(CACHE_LOGIN_JOBS).sort(),
  );
  const forkContext = (event_name, head, forks) => ({
    github: {
      event_name,
      repository: UPSTREAM,
      event:
        event_name === "pull_request"
          ? {
              pull_request: {
                head: { repo: head === undefined ? {} : { full_name: head } },
              },
            }
          : {},
    },
    needs: {
      [FORK_SIGNAL_JOB]: { outputs: forks === undefined ? {} : { forks } },
    },
  });
  // Every job but the images job loads that job's artifacts.
  const handedOver = (id) => !IMAGE_JOBS.has(id);
  // No image job is left out of the table above.
  assert.deepEqual(
    Object.keys(workflow.jobs)
      .filter((id) => id.startsWith("e2e-images"))
      .sort(),
    [...IMAGE_JOBS].sort(),
  );
  for (const [id, bakeName] of Object.entries(CACHE_LOGIN_JOBS)) {
    const job = workflow.jobs[id];
    // Package read stays read-only (images reach legs through download-artifact's
    // own run access). e2e-images-frontend uses the fork-gated Blacksmith pool
    // (skipping Docker data-root relocation); the other Docker jobs stay hosted.
    const expectedRunsOn = MOVED["e2e-ci"].includes(id)
      ? `\${{ ${POOL} && '${OFF_POOL}' || 'ubuntu-latest' }}`
      : "ubuntu-latest";
    assert.equal(job["runs-on"], expectedRunsOn, id);
    assert.deepEqual(
      job.permissions,
      { contents: "read", packages: "read" },
      id,
    );
    // A leg waits for the image jobs it loads from, and for no other, but
    // never for their success. The frontend jobs are the core job's steps and
    // env, with their own matrix entry.
    assert.deepEqual(
      needsOf(job)
        .filter((need) => IMAGE_JOBS.has(need))
        .sort(),
      [...(LEG_IMAGE_JOBS[id] ?? [])].sort(),
      id,
    );
    assert.doesNotMatch(String(job.if ?? ""), /e2e-images/, id);
    // The shared frontend job builds the single default frontend image with no
    // build-time variant flags; runtime container env enables UI flags per leg.
    // It skips Docker data-root relocation so Blacksmith's disk layout works.
    if (id === FRONTEND_IMAGE_JOB) {
      assert.deepEqual(job.strategy.matrix.include, [
        { image: "frontend", target: "frontend" },
      ]);
      assert.deepEqual(Object.keys(job.env ?? {}), ["E2E_STACK"]);
      const reclaim = job.steps.find(
        (step) => step.name === "Reclaim runner disk",
      );
      assert.equal(reclaim?.if, "matrix.image != 'frontend'");
    }
    if (!handedOver(id)) {
      assert.deepEqual(job.steps, workflow.jobs[IMAGES_JOB].steps, id);
      assert.deepEqual(job.env, workflow.jobs[IMAGES_JOB].env, id);
      assert.equal(
        job.strategy.matrix.include.length,
        id === IMAGES_JOB ? 5 : 1,
        id,
      );
    }
    assert.ok(needsOf(job).includes(FORK_SIGNAL_JOB), id);
    assert.doesNotMatch(
      JSON.stringify(job.env ?? {}),
      /DOCKER_CONFIG|BUILDX_CONFIG/,
      id,
    );
    const logins = job.steps.filter((step) =>
      step.uses?.startsWith("docker/login-action@"),
    );
    assert.equal(logins.length, 1, id);
    const [login] = logins;
    assert.equal(login.if, CACHE_LOGIN, id);
    // This job's own token (packages: read only): no PAT, no other secret.
    assert.ok(
      ["${{ secrets.GITHUB_TOKEN }}", "${{ github.token }}"].includes(
        login.with.password,
      ),
      id,
    );
    assert.deepEqual(
      Object.keys(login.with).sort(),
      ["logout", "password", "registry", "username"],
      id,
    );
    assert.equal(login.with.registry, "ghcr.io", id);
    assert.equal(login.with.logout, false, id);
    assert.deepEqual(login.env, { DOCKER_CONFIG: PRIVATE_CONFIG }, id);
    for (const event_name of [
      "pull_request",
      "merge_group",
      "push",
      "schedule",
      "workflow_dispatch",
    ])
      for (const head of [UPSTREAM, "someone/future-agi", undefined])
        for (const forks of [undefined, "", "true", "false", "unknown"]) {
          const expected =
            (event_name === "pull_request" && head === UPSTREAM) ||
            (event_name === "merge_group" && forks === "false") ||
            ["push", "schedule", "workflow_dispatch"].includes(event_name);
          assert.equal(
            evaluate(login.if, forkContext(event_name, head, forks)),
            expected,
            `${id}: ${event_name} ${head} ${forks}`,
          );
        }
    // The cases the gate names: a fork pull request never logs in, whatever the
    // fork job says; a merge group with a fork, an error or no answer does not either.
    assert.equal(
      evaluate(
        login.if,
        forkContext("pull_request", "someone/future-agi", undefined),
      ),
      false,
      id,
    );
    assert.equal(
      evaluate(
        login.if,
        forkContext("pull_request", "someone/future-agi", "false"),
      ),
      false,
      id,
    );
    assert.equal(
      evaluate(login.if, forkContext("pull_request", undefined, "false")),
      false,
      id,
    );
    assert.equal(
      evaluate(login.if, forkContext("merge_group", undefined, "true")),
      false,
      id,
    );
    assert.equal(
      evaluate(login.if, forkContext("merge_group", undefined, undefined)),
      false,
      id,
    );
    assert.equal(
      evaluate(login.if, forkContext("merge_group", undefined, "")),
      false,
      id,
    );
    assert.equal(
      evaluate(login.if, forkContext("merge_group", undefined, "false")),
      true,
      id,
    );
    // End to end from the fork check's answer: only its proof logs a group in.
    for (const pool of ["", "hosted", "blacksmith"]) {
      const forks = evaluate(inner(FORKS_OUTPUT), {
        steps: { forks: { outputs: { pool } } },
      });
      assert.equal(
        evaluate(login.if, forkContext("merge_group", undefined, forks)),
        pool === "blacksmith",
        `${id}: ${pool}`,
      );
    }
    // The login and the bake share a private Docker config; buildx keeps the
    // builder setup-buildx made; the next step deletes the config, pass or fail.
    const at = job.steps.indexOf(login);
    const bake = job.steps.findIndex((step) => step.name === bakeName);
    assert.ok(at < bake, id);
    assert.equal(job.steps[bake].if, undefined, id);
    // A leg's bake step also gets the images job's result; the images job's
    // step gets its matrix entry. No token reaches either.
    assert.deepEqual(
      job.steps[bake].env,
      handedOver(id)
        ? {
            DOCKER_CONFIG: PRIVATE_CONFIG,
            E2E_IMAGES: "${{ needs.e2e-images.result }}",
          }
        : {
            DOCKER_CONFIG: PRIVATE_CONFIG,
            BAKE_SET: "${{ matrix.set }}",
            TARGET: "${{ matrix.target }}",
          },
      id,
    );
    assert.ok(
      job.steps[bake].run.startsWith(
        'mkdir -p -m 0700 "$DOCKER_CONFIG"\nexport BUILDX_CONFIG="$HOME/.docker/buildx"\n',
      ),
      id,
    );
    const cleanup = job.steps[bake + 1];
    assert.equal(cleanup.name, "Delete the private registry config", id);
    assert.equal(cleanup.if, "always()", id);
    assert.equal(cleanup.run, 'rm -rf -- "$RUNNER_TEMP/ghcr-ro"', id);
    // No other step (the later ones run the candidate's harness and stack)
    // names the config or moves Docker's config.
    job.steps.forEach((step, index) => {
      if (![at, bake, bake + 1].includes(index))
        assert.doesNotMatch(
          JSON.stringify(step),
          /ghcr-ro|DOCKER_CONFIG|BUILDX_CONFIG/,
          `${id}: ${step.name ?? step.uses}`,
        );
    });
  }
  // The deletion works whether or not the login ran.
  const dir = mkdtempSync(path.join(tmpdir(), "ghcr-ro-"));
  try {
    const cleanup = workflow.jobs.e2e.steps.find(
      (step) => step.name === "Delete the private registry config",
    );
    for (const loggedIn of [true, false]) {
      if (loggedIn) {
        mkdirSync(path.join(dir, "ghcr-ro"), { mode: 0o700 });
        writeFileSync(
          path.join(dir, "ghcr-ro", "config.json"),
          '{"auths":{"ghcr.io":{}}}',
        );
      }
      const result = spawnSync(
        "bash",
        ["--noprofile", "--norc", "-eo", "pipefail", "-c", cleanup.run],
        {
          cwd: dir,
          encoding: "utf8",
          env: { PATH: process.env.PATH, RUNNER_TEMP: dir },
        },
      );
      assert.equal(result.status, 0, result.stderr);
      assert.equal(
        existsSync(path.join(dir, "ghcr-ro")),
        false,
        String(loggedIn),
      );
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("a merge group whose layer cache login fails builds cold instead of failing the job", () => {
  const workflow = parse(read(workflowFile("e2e-ci")));
  for (const id of Object.keys(CACHE_LOGIN_JOBS)) {
    const login = workflow.jobs[id].steps.find((step) =>
      step.uses?.startsWith("docker/login-action@"),
    );
    assert.ok(login, id);
    // Only a merge group tolerates the failure; a failed pull request, push,
    // nightly or dispatch login fails the job.
    assert.equal(
      login["continue-on-error"],
      "${{ github.event_name == 'merge_group' }}",
      id,
    );
  }
});
