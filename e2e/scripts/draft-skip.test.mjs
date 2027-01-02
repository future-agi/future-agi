// Draft pull requests do not start the heavy suites of Backend CI, E2E CI,
// Frontend Develop, Standalone install CI and Update CI, nor the Update
// rehearsal milestones, the Update real boot smoke, the Helm kind installs,
// the Frontend image build, Model serving CI and the Collector tests. Marking a
// pull request ready for review starts the full run, which becomes the
// workflow's newest suite for the head commit. Lightweight checks still run on
// a draft.
//
// A gate ("Backend Tests Pass", "E2E Tests Pass", "Frontend Develop Pass") is
// never skipped. Its check sits on the head commit, which several pull
// requests can share, and GitHub counts a skipped required check as passing.
// So on a draft's run, every attempt and every base branch, the gate runs and
// its last step fails it with a "Draft pull request" error. No other pull
// request on the same head can pass on a draft's run. Marking the pull request
// ready for review starts a run whose gate judges the suites that ran.
//
// Update CI's Real rehearsals carry no draft term of their own: the changes
// job's decision (scripts/update-rehearsal-decision.sh, with DRAFT) skips them
// on a draft, and the update-rehearsal label still runs them.
// deploy/tests/test_update_rehearsal_decision.py pins that decision.
//
// AgentCC Gateway CI is not draft-gated, by decision: see its test below.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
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
const flat = (value) =>
  String(value ?? "")
    .replace(/\s+/g, " ")
    .trim();

const NOT_DRAFT =
  "(github.event_name != 'pull_request' || !github.event.pull_request.draft)";
const GATE = "${{ always() }}";
const DRAFT_STEP = "Fail while the pull request is a draft";
const DRAFT_STEP_IF =
  "${{ !cancelled() && github.event_name == 'pull_request' && github.event.pull_request.draft }}";
const NOTICE_STEP =
  "Draft pull request, heavy suites wait for ready for review";
const NOTICE_IF =
  "github.event_name == 'pull_request' && github.event.pull_request.draft";
const TYPES = ["opened", "synchronize", "reopened", "ready_for_review"];

// The top-level && terms of a job condition, or null when it has a top-level
// ||. A heavy job must have NOT_DRAFT as one of these terms: then a draft
// makes the whole condition false, whatever the other terms say.
const conjuncts = (condition) => {
  const text = flat(condition)
    .replace(/^\$\{\{\s*/, "")
    .replace(/\s*\}\}$/, "");
  const terms = [];
  let depth = 0;
  let quoted = false;
  let start = 0;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === "'") quoted = !quoted;
    else if (quoted) continue;
    else if (c === "(") depth++;
    else if (c === ")") depth--;
    else if (depth === 0 && text.startsWith("||", i)) return null;
    else if (depth === 0 && text.startsWith("&&", i)) {
      terms.push(text.slice(start, i).trim());
      start = i + 2;
      i++;
    }
  }
  terms.push(text.slice(start).trim());
  return terms;
};

// True when a condition can hold only for a merge group: the merge_group
// comparison is one of its top-level AND terms and nothing is ORed at the top.
const mergeGroupOnly = (condition) =>
  (conjuncts(condition) ?? []).includes("github.event_name == 'merge_group'");

test("only a condition ANDed with merge_group counts as merge-group-only", () => {
  assert.equal(
    mergeGroupOnly(
      "github.event_name == 'merge_group' && vars.MERGE_GROUP_SCOPE == 'on'",
    ),
    true,
  );
  assert.equal(
    mergeGroupOnly("${{ github.event_name == 'merge_group' }}"),
    true,
  );
  assert.equal(
    mergeGroupOnly("vars.X == 'on' && github.event_name == 'merge_group'"),
    true,
  );
  // An OR inside parentheses is one AND term: still merge groups only.
  assert.equal(
    mergeGroupOnly(
      "github.event_name == 'merge_group' && (vars.A == 'on' || vars.B == 'on')",
    ),
    true,
  );
  // Reachable from a pull request: an OR at the top, or no merge_group term.
  assert.equal(
    mergeGroupOnly(
      "github.event_name == 'merge_group' || github.event_name == 'pull_request'",
    ),
    false,
  );
  assert.equal(
    mergeGroupOnly(
      "github.event_name == 'merge_group' && vars.X == 'on' || always()",
    ),
    false,
  );
  assert.equal(
    mergeGroupOnly(
      "(github.event_name == 'merge_group' || github.event_name == 'push')",
    ),
    false,
  );
  assert.equal(mergeGroupOnly("github.event_name != 'pull_request'"), false);
  assert.equal(mergeGroupOnly(undefined), false);
});

// Concurrency, unchanged by the draft condition. Either way a draft's run never
// cancels the ready_for_review run, which is always the newer one.
//   BY_REF:  one group per pull request; any newer pull request run (the
//            ready_for_review run included) cancels the one in progress.
//   SUPERSEDE_BY_REF: as BY_REF, and in the merge queue (one group per queue
//            ref) a first-attempt run cancels the run of the stale commit a
//            rebuilt group replaced; a manual re-run (attempt 2+) never cancels.
//   BY_PR:   one group per pull request on the first attempt; only a push
//            cancels. The ready_for_review run waits for a draft's run, whose
//            heavy jobs skipped, and then runs in full.
const BY_REF = {
  cancel: "${{ github.event_name == 'pull_request' }}",
  group: /github\.ref\b/,
};
const SUPERSEDE_BY_REF = {
  cancel:
    "${{ github.event_name == 'pull_request' || (github.event_name == 'merge_group' && github.run_attempt == '1') }}",
  group: BY_REF.group,
};
// A re-run (attempt 2 or later) of a pull request run never cancels. The
// ready_for_review run is attempt 1, so it still cancels a draft's run.
const FRONTEND_BY_REF = {
  cancel:
    "${{ github.event_name == 'pull_request' && github.run_attempt == '1' }}",
  group: BY_REF.group,
};
const BY_PR = {
  cancel:
    "${{ github.event_name == 'pull_request' && github.event.action == 'synchronize' && github.run_attempt == '1' }}",
  group: /format\('pr-\{0\}', github\.event\.pull_request\.number\)/,
};

// Every job of each workflow is classified, so a new job must say whether a
// draft runs it. notice: the changes job says why the suites skipped (only
// workflows with a changes job).
//   heavy:     NOT_DRAFT is a top-level && term of its condition
//   gate:      the aggregate, with exactly GATE and DRAFT_STEP last
//   light:     runs on a draft as before (no draft term)
//   derived:   skips because the named job skipped (implicit success(), or
//              the named result check)
//   decided:   no draft term; skips on a draft because its condition needs
//              the named changes output, which the decision sets false there
//   elsewhere: never runs on a pull request (the named condition says so)
const WORKFLOWS = {
  "backend-ci.yml": {
    types: TYPES,
    concurrency: SUPERSEDE_BY_REF,
    notice: true,
    gate: ["backend-tests", "Backend Tests Pass"],
    heavy: [
      "plan",
      "test",
      "saml-multiworker",
      "owned-session",
      "migrated-database",
      "agentic-eval",
      "extended-overlay",
      "attachment-schema-isolated",
    ],
    // shard-runner runs for opted-in merge groups only, never on a pull request.
    light: [
      "policy-self-test",
      "changes",
      "update-safety",
      "slim-smoke",
      "code-executor-base-pin",
      "shard-runner",
    ],
    derived: {
      collection: ["test", "needs.test.result != 'skipped'"],
      "terminal-parity": ["test", "needs.test.result != 'skipped'"],
      "candidate-receipt": [
        "backend-tests",
        "needs.backend-tests.result == 'success'",
      ],
      // The GCE shard run exists for merge groups only; its results and reruns wait on it.
      "gce-result": ["gce", "needs.gce.result == 'success'"],
      "gce-rerun": ["gce", "needs.gce.result == 'success'"],
      // Log only (BACKEND_IMPACT_MODE=log): it reads the shards' results.
      "impact-log": ["test", "needs.test.result == 'success'"],
    },
    elsewhere: {
      timings: "github.event_name == 'push'",
      "contract-drift": "github.event_name == 'push'",
      "released-migrations-dev": "github.event_name == 'push'",
      // The release gate's forced full run (release-images.yml backend_tests).
      certification: "inputs.scope == 'full'",
      "queue-pool": "github.event_name == 'merge_group'",
      gce: "github.event_name == 'merge_group'",
      "gce-records": "github.event_name == 'merge_group'",
    },
  },
  "e2e-ci.yml": {
    types: TYPES,
    concurrency: SUPERSEDE_BY_REF,
    notice: true,
    gate: ["e2e-tests", "E2E Tests Pass"],
    heavy: [
      "skill-packages",
      "lock-wheels",
      "e2e",
      "skills",
      "campaign-executor",
      "skills-journeys",
      "skills-receipts",
      "error-feed",
      "error-feed-db-control",
      "report",
      "db-reuse",
    ],
    light: ["changes"],
    derived: {
      "candidate-receipt": ["e2e-tests", "needs.e2e-tests.result == 'success'"],
    },
    // queue-pool only picks the merge queue's runner pool; queue-forks only
    // answers whether a merge group may log in for the layer cache.
    elsewhere: {
      "queue-pool": "github.event_name == 'merge_group'",
      "queue-forks": "github.event_name == 'merge_group'",
      // A pull request's legs read the shared layer cache and build their own.
      ...Object.fromEntries(
        ["e2e-images", "e2e-images-frontend"].map((id) => [
          id,
          `contains(fromJSON('["merge_group","push","schedule","workflow_dispatch"]'), github.event_name)`,
        ]),
      ),
    },
  },
  "frontend-develop.yml": {
    types: TYPES,
    concurrency: FRONTEND_BY_REF,
    notice: true,
    gate: ["frontend-develop-pass", "Frontend Develop Pass"],
    heavy: ["quality-and-tests", "vitest", "build-check"],
    light: ["changes", "develop-summary"],
    derived: {
      "performance-tests": ["build-check", null],
      // Skipped with the shards: it runs only when they ran.
      "vitest-count": ["vitest", "needs.vitest.result != 'skipped'"],
    },
    elsewhere: {},
  },
  "standalone-ci.yml": {
    types: TYPES,
    concurrency: BY_REF,
    notice: true,
    gate: null,
    heavy: [
      "standalone-install",
      "distributed-install",
      "upgrade",
      "standalone-compose-default-smoke",
    ],
    light: ["changes", "standalone-unit", "selfhost-tests"],
    derived: {},
    elsewhere: {},
  },
  "update-ci.yml": {
    types: [
      "opened",
      "synchronize",
      "reopened",
      "edited",
      "labeled",
      "ready_for_review",
    ],
    // No merge_group trigger: Update CI is not a required check.
    concurrency: BY_REF,
    notice: true,
    gate: null,
    heavy: ["unit", "e2e", "backup"],
    light: ["changes", "safety", "compose", "daemon-storage"],
    derived: {},
    decided: {
      "automatic-upgrade": "needs.changes.outputs.upgrade == 'true'",
      "distributed-trials-upgrade": "needs.changes.outputs.upgrade == 'true'",
      "automatic-a-b-c": "needs.changes.outputs.abc == 'true'",
    },
    elsewhere: {},
  },
  // None of these is a required check (the required ones are Backend Tests
  // Pass, E2E Tests Pass and Python Lint Pass), and none has a changes job
  // that runs on a pull request (the Collector's runs for merge groups only).
  "update-rehearsal-milestones.yml": {
    types: TYPES,
    concurrency: BY_PR,
    notice: false,
    gate: null,
    heavy: [
      "source-snapshot",
      "target-readiness",
      "failure-restore",
      "interruption-restore",
      "backup-integrity",
    ],
    light: [],
    derived: {},
    elsewhere: {},
  },
  "update-real-boot-smoke.yml": {
    types: TYPES,
    concurrency: BY_PR,
    notice: false,
    gate: null,
    heavy: ["boot"],
    light: [],
    derived: {},
    elsewhere: {},
  },
  "helm-ci.yml": {
    types: TYPES,
    concurrency: BY_REF,
    notice: false,
    gate: null,
    heavy: ["kind"],
    light: ["static", "release-tools"],
    derived: {},
    elsewhere: {},
  },
  "frontend-image-ci.yml": {
    types: TYPES,
    concurrency: BY_REF,
    notice: false,
    gate: null,
    heavy: ["entrypoint-image"],
    light: [],
    derived: {},
    elsewhere: {},
  },
  "model-serving-ci.yml": {
    types: TYPES,
    concurrency: SUPERSEDE_BY_REF,
    notice: false,
    gate: null,
    heavy: ["unit"],
    light: [],
    derived: {},
    elsewhere: {},
  },
  "fi-collector-ci.yml": {
    types: TYPES,
    concurrency: BY_PR,
    notice: false,
    gate: null,
    heavy: ["collector", "integration", "otlp-benchmark-smoke", "replicated"],
    light: ["compose"],
    derived: {},
    // changes (the landed-base selection) runs for merge groups only.
    elsewhere: { changes: "github.event_name == 'merge_group'" },
  },
};

// GitHub's expression semantics for the conditions this file pins: a missing
// pull_request object reads as null, so `.draft` is null too. The run is not
// being cancelled.
const evaluate = (expression, github) =>
  new Function(
    "github",
    `return ${expression
      .replace(/^\$\{\{\s*/, "")
      .replace(/\s*\}\}$/, "")
      .replaceAll("always()", "true")
      .replaceAll("cancelled()", "false")
      .replaceAll(
        "github.event.pull_request.draft",
        "github.event.pull_request?.draft",
      )};`,
  )(github);

const EVENTS = [
  // event, draft, attempt, base branch, heavy jobs run, the draft step fails the gate
  ["push", undefined, "1", undefined, true, false],
  ["merge_group", undefined, "1", undefined, true, false],
  ["schedule", undefined, "1", undefined, true, false],
  ["workflow_dispatch", undefined, "1", undefined, true, false],
  ["pull_request", false, "1", "dev", true, false],
  ["pull_request", false, "2", "main", true, false],
  // A draft's run fails its gate on every base, the ones outside the merge
  // queue (main, feature branches) included, and on every attempt.
  ["pull_request", true, "1", "dev", false, true],
  ["pull_request", true, "1", "main", false, true],
  ["pull_request", true, "1", "feature/x", false, true],
  ["pull_request", true, "2", "main", false, true],
  ["pull_request", true, "3", "dev", false, true],
];

// Evaluates what the workflows hold, not this file's constants: each heavy
// job's draft term, each gate's condition and its draft step's condition.
test("a draft's run skips the heavy jobs, and its gate runs and fails", () => {
  for (const [file, spec] of Object.entries(WORKFLOWS)) {
    const { jobs } = load(file);
    const terms = spec.heavy.map((name) => {
      const term = (conjuncts(jobs[name].if) ?? []).find((t) =>
        t.includes("pull_request.draft"),
      );
      assert.ok(term, `${file} ${name}: no draft term in ${jobs[name].if}`);
      return [name, term];
    });
    const gate = spec.gate ? jobs[spec.gate[0]] : null;
    const step = gate?.steps.find((s) => s.name === DRAFT_STEP);
    if (gate) {
      assert.ok(step, `${file}: no draft step`);
      assert.doesNotMatch(step.if, /base_ref|run_attempt/, file);
    }
    for (const [
      event_name,
      draft,
      run_attempt,
      base_ref,
      heavy,
      fails,
    ] of EVENTS) {
      const github = {
        event_name,
        run_attempt,
        base_ref,
        event:
          event_name === "pull_request"
            ? { pull_request: { draft, base: { ref: base_ref } } }
            : {},
      };
      const label = `${file} ${event_name} draft=${draft} attempt=${run_attempt} base=${base_ref}`;
      for (const [name, term] of terms)
        assert.equal(evaluate(term, github), heavy, `${name} ${label}`);
      if (!gate) continue;
      // The gate is never skipped: a skipped required check would count as
      // passing for any other pull request on the same head commit.
      assert.equal(evaluate(gate.if, github), true, label);
      assert.equal(evaluate(step.if, github), fails, label);
    }
  }
});

test("a heavy job's draft term must be a top-level && term", () => {
  assert.deepEqual(
    conjuncts(`\${{ !cancelled() && a == 'x' && ${NOT_DRAFT} }}`),
    ["!cancelled()", "a == 'x'", NOT_DRAFT],
  );
  assert.deepEqual(conjuncts(`contains(x || '', '"a":true') && ${NOT_DRAFT}`), [
    "contains(x || '', '\"a\":true')",
    NOT_DRAFT,
  ]);
  // Would run on a draft whenever X holds.
  assert.equal(conjuncts(`X || ${NOT_DRAFT}`), null);
  assert.equal(conjuncts(`X && Y || ${NOT_DRAFT}`), null);
  assert.ok(!conjuncts(`!(X && ${NOT_DRAFT})`).includes(NOT_DRAFT));
  assert.ok(!conjuncts(`(X || ${NOT_DRAFT})`).includes(NOT_DRAFT));
  assert.ok(!conjuncts("a == 'x && (y'").includes(NOT_DRAFT));
});

test("the ready_for_review run replaces a draft's run or waits for it", () => {
  const run = (action, run_attempt = "1") => ({
    event_name: "pull_request",
    event: { action },
    run_attempt,
  });
  // Each workflow's own cancel-in-progress, not this file's constants.
  for (const [file, spec] of Object.entries(WORKFLOWS)) {
    const cancel = load(file).concurrency["cancel-in-progress"];
    if (spec.concurrency !== BY_PR) {
      // The newer run cancels the draft's run still in progress.
      assert.equal(evaluate(cancel, run("ready_for_review")), true, file);
    } else {
      // Only a push cancels; the ready_for_review run queues behind the
      // draft's run and is not cancelled by it.
      assert.equal(evaluate(cancel, run("ready_for_review")), false, file);
      assert.equal(evaluate(cancel, run("synchronize")), true, file);
      assert.equal(evaluate(cancel, run("synchronize", "2")), false, file);
    }
  }
});

for (const [file, spec] of Object.entries(WORKFLOWS)) {
  test(`${file}: a draft's run skips the heavy jobs, and ready_for_review starts the full run`, () => {
    const workflow = load(file);
    const { jobs } = workflow;

    assert.deepEqual(workflow.on.pull_request.types, spec.types);
    assert.equal(
      workflow.concurrency["cancel-in-progress"],
      spec.concurrency.cancel,
    );
    assert.match(flat(workflow.concurrency.group), spec.concurrency.group);

    const classified = [
      ...spec.heavy,
      ...spec.light,
      ...Object.keys(spec.derived),
      ...Object.keys(spec.decided ?? {}),
      ...Object.keys(spec.elsewhere),
      ...(spec.gate ? [spec.gate[0]] : []),
    ];
    assert.deepEqual(
      [...classified].sort(),
      Object.keys(jobs).sort(),
      "every job is classified once",
    );
    assert.equal(new Set(classified).size, classified.length);

    for (const name of spec.heavy) {
      assert.ok(
        conjuncts(jobs[name].if)?.includes(NOT_DRAFT),
        `${name}: ${jobs[name].if}`,
      );
    }
    for (const name of spec.light) {
      assert.ok(
        !flat(jobs[name].if).includes("pull_request.draft"),
        `${name} still runs on a draft`,
      );
    }
    for (const [name, [dependency, check]] of Object.entries(spec.derived)) {
      assert.ok(
        [jobs[name].needs].flat().includes(dependency),
        `${name} needs ${dependency}`,
      );
      const condition = flat(jobs[name].if);
      if (check) assert.ok(condition.includes(check), `${name}: ${condition}`);
      // With no status function the implicit success() skips it with its dependency.
      else assert.doesNotMatch(condition, /always\(\)|cancelled\(\)/, name);
    }
    for (const [name, check] of Object.entries(spec.decided ?? {})) {
      const condition = flat(jobs[name].if);
      assert.ok(
        !condition.includes("pull_request.draft"),
        `${name}: draft goes through the decision only`,
      );
      assert.ok(condition.includes(check), `${name}: ${condition}`);
    }
    if (spec.decided) {
      // The decision reads whether the pull request is a draft.
      const decide = jobs.changes.steps.filter((step) => step.id === "decide");
      assert.equal(decide.length, 1);
      assert.equal(
        decide[0].env.DRAFT,
        "${{ github.event_name == 'pull_request' && github.event.pull_request.draft }}",
      );
    }
    for (const [name, check] of Object.entries(spec.elsewhere)) {
      assert.ok(
        flat(jobs[name].if).includes(check),
        `${name}: ${jobs[name].if}`,
      );
    }
    if (spec.gate) {
      const [id, name] = spec.gate;
      assert.equal(jobs[id].name.split(" #")[0].trim(), name);
      assert.equal(jobs[id].if, GATE);
      // The draft step is the gate's last step and fails it with a labelled
      // error; it runs even when an earlier verdict step already failed.
      const draft = jobs[id].steps.filter((step) => step.name === DRAFT_STEP);
      assert.equal(draft.length, 1);
      assert.equal(jobs[id].steps.at(-1), draft[0]);
      assert.equal(draft[0].if, DRAFT_STEP_IF);
      assert.equal(draft[0]["continue-on-error"], undefined);
      const result = spawnSync("bash", ["-c", draft[0].run], {
        encoding: "utf8",
      });
      assert.equal(result.status, 1, result.stderr);
      assert.match(
        result.stdout,
        /^::error title=Draft pull request::.*skipped while this pull request is a draft\. Mark it ready for review to run them\.\n$/,
      );
    } else {
      for (const job of Object.values(jobs)) {
        assert.ok(
          !(job.steps ?? []).some((step) => step.name === DRAFT_STEP),
          file,
        );
      }
    }

    // The changes job says why the suites skipped, only on a draft's run.
    if (!spec.notice) {
      // A changes job that runs for merge groups only never sees a draft.
      if (jobs.changes !== undefined)
        assert.ok(
          mergeGroupOnly(jobs.changes.if),
          `${file} has a changes job: give it the notice step`,
        );
      return;
    }
    const notice = jobs.changes.steps.filter(
      (step) => step.name === NOTICE_STEP,
    );
    assert.equal(notice.length, 1);
    assert.equal(notice[0].if, NOTICE_IF);
    const result = spawnSync("bash", ["-c", notice[0].run], {
      encoding: "utf8",
    });
    assert.equal(result.status, 0, result.stderr);
    assert.match(
      result.stdout,
      /^::notice title=Draft pull request::.*skipped while this pull request is a draft\. Mark it ready for review to start the full run\.\n$/,
    );
    // Where there is a gate, the notice says it fails rather than skips.
    if (spec.gate)
      assert.match(result.stdout, new RegExp(`::${spec.gate[1]} fails `));
  });
}

// Decision: AgentCC Gateway CI runs in full on a draft: the generated-contract
// check and the image build, the Go tests and the race-detector pass. On a pull
// request these jobs run only for gateway paths. This test keeps them ungated,
// with GitHub's default activity types (no ready_for_review: a draft's run is
// already the full run).
const GATEWAY_TESTS = [
  "gateway-server-tests",
  "gateway-package-tests",
  "gateway-race",
];
test("agentcc-gateway-ci.yml: not draft-gated, by decision", () => {
  const workflow = load("agentcc-gateway-ci.yml");
  assert.equal(workflow.on.pull_request?.types, undefined);
  assert.deepEqual(Object.keys(workflow.jobs), [
    "changes",
    "gateway",
    ...GATEWAY_TESTS,
    "gateway-pass",
  ]);
  const { changes, "gateway-pass": pass, ...heavy } = workflow.jobs;
  for (const job of Object.values(heavy)) {
    assert.ok(!flat(job.if).includes("pull_request.draft"), flat(job.if));
    assert.ok(
      !(job.steps ?? []).some((step) =>
        flat(step.if).includes("pull_request.draft"),
      ),
    );
  }
  assert.ok(
    heavy.gateway.steps.some(
      (step) => step.name === "Check generated gateway contracts",
    ),
  );
});

// Each test job runs the part that its place in the matrix names, out of as many
// parts as the matrix has jobs. A number written by hand, or a job that a matrix
// key leaves out, could leave tests that no job runs.
test("agentcc-gateway-ci.yml: the parts of the gateway tests are the jobs of the matrix", () => {
  const { jobs } = load("agentcc-gateway-ci.yml");
  const part =
    "--index ${{ strategy.job-index }} --total ${{ strategy.job-total }} ";
  const commands = GATEWAY_TESTS.map((name) => {
    const { strategy, steps } = jobs[name];
    assert.deepEqual(Object.keys(strategy.matrix), ["part"], name);
    assert.deepEqual(
      strategy.matrix.part,
      strategy.matrix.part.map((_, index) => index + 1),
      name,
    );
    const runs = steps.filter((step) =>
      flat(step.run).includes("ci_test_part"),
    );
    for (const step of runs) {
      assert.ok(flat(step.run).includes(part), `${name}: ${flat(step.run)}`);
      assert.ok([undefined, "${{ !cancelled() }}"].includes(step.if), name);
    }
    return runs.map((step) => flat(step.run));
  });
  // The package that one step leaves out is the one that another step divides.
  const [[server], [packages], [raceAgentcc, racePackages]] = commands;
  assert.deepEqual(
    commands.map((runs) => runs.length),
    [1, 1, 2],
  );
  assert.ok(server.endsWith(" ./internal/server"));
  assert.ok(packages.includes("--without ./internal/server "));
  assert.ok(packages.endsWith(" ./..."));
  assert.ok(raceAgentcc.endsWith(" ./cmd/agentcc"));
  assert.ok(racePackages.includes("--without ./cmd/agentcc "));
  assert.ok(racePackages.endsWith(" ./cmd/agentcc/..."));
});

test("Gateway Tests Pass needs every gateway job to succeed", () => {
  const { jobs } = load("agentcc-gateway-ci.yml");
  const pass = jobs["gateway-pass"];
  const heavy = ["gateway", ...GATEWAY_TESTS];
  assert.equal(flat(pass.if), GATE);
  assert.deepEqual(pass.needs, ["changes", ...heavy]);
  const [step] = pass.steps;
  assert.equal(
    flat(step.env.RESULTS),
    heavy.map((job) => `\${{ needs.${job}.result }}`).join(" "),
  );
  const status = (results, changed = "true", changes = "success") =>
    spawnSync("bash", ["-c", step.run], {
      encoding: "utf8",
      env: {
        ...process.env,
        CHANGES: changes,
        GATEWAY_CHANGED: changed,
        RESULTS: results.join(" "),
      },
    }).status;
  const all = (result) => heavy.map(() => result);
  assert.equal(status(all("success")), 0);
  assert.equal(status(all("skipped"), "false"), 0);
  assert.equal(status(all("skipped"), "true"), 1);
  assert.equal(status(all("skipped"), ""), 1);
  assert.equal(status(all("success"), "true", "failure"), 1);
  for (const index of heavy.keys()) {
    for (const result of ["failure", "cancelled", "skipped", ""]) {
      const results = all("success").with(index, result);
      assert.equal(status(results), 1, `${heavy[index]}: ${result}`);
      assert.equal(status(results, "false"), 1, `${heavy[index]}: ${result}`);
    }
  }
});

// Besides the draft step, the verdict steps fail on a draft's run whenever
// the plan selected suites, since the draft condition skipped them.
test("Backend Tests Pass fails when the plan selected suites that were skipped", () => {
  const gate = load("backend-ci.yml").jobs["backend-tests"].steps.find(
    (step) => step.id === "verdict",
  );
  // What a draft's run leaves: the light jobs ran as selected, and every
  // heavy job (and those waiting on the shards) skipped.
  const ran = (selected) => ({
    result: selected === "true" ? "success" : "skipped",
  });
  const needs = (backend) => ({
    changes: {
      result: "success",
      outputs: {
        backend,
        metrics: backend,
        update_safety: "false",
        executor_base: "false",
        internal: "false",
        // The shard plan: one planned shard when the backend suite is selected.
        shards: JSON.stringify({
          include: backend === "true" ? [{ suite: "pytest", group: 1 }] : [],
        }),
      },
    },
    // The GCE shard run and its results exist for merge groups only.
    gce: { result: "skipped" },
    "gce-result": { result: "skipped" },
    "gce-rerun": { result: "skipped" },
    "policy-self-test": { result: "success" },
    "update-safety": ran(backend),
    "code-executor-base-pin": { result: "skipped" },
    "slim-smoke": ran(backend),
    ...Object.fromEntries(
      [
        "plan",
        "test",
        "collection",
        "terminal-parity",
        "saml-multiworker",
        "owned-session",
        "migrated-database",
        "agentic-eval",
        "attachment-schema-isolated",
      ].map((job) => [job, { result: "skipped" }]),
    ),
  });
  const run = (backend) =>
    spawnSync("bash", ["-c", gate.run], {
      encoding: "utf8",
      env: { ...process.env, NEEDS: JSON.stringify(needs(backend)) },
    }).status;
  // Selected, then skipped by the draft condition: the verdict is false (jq -e
  // exits 1; an exit of 5 would mean the fixture broke the program).
  assert.equal(run("true"), 1);
  // Nothing selected: the skips are the plan's, and this step passes as
  // before (on a draft the draft step still fails the gate).
  assert.equal(run("false"), 0);
});

test("E2E Tests Pass fails when the plan selected suites that were skipped", () => {
  const [suite, skills, feed] = load("e2e-ci.yml").jobs["e2e-tests"].steps;
  const status = (step, env) =>
    spawnSync("bash", ["-c", step.run], {
      encoding: "utf8",
      env: { ...process.env, ...env },
    }).status;
  assert.equal(
    status(suite, {
      CHANGES: "success",
      E2E_NEEDED: "true",
      E2E: "skipped",
      REPORT: "skipped",
    }),
    1,
  );
  assert.equal(status(skills, { E2E_NEEDED: "true", SKILLS: "skipped" }), 1);
  const noRestore = { RESTORED: "false", CONTROL: "skipped" };
  assert.equal(
    status(feed, { NEEDED: "true", ERROR_FEED: "skipped", ...noRestore }),
    1,
  );
  // Legs that restored the saved dump, with their database control skipped.
  assert.equal(
    status(feed, {
      NEEDED: "true",
      ERROR_FEED: "success",
      RESTORED: "true",
      CONTROL: "skipped",
    }),
    1,
  );
  // Nothing selected: these steps pass as before (on a draft the draft step
  // still fails the gate).
  assert.equal(
    status(suite, {
      CHANGES: "success",
      E2E_NEEDED: "false",
      E2E: "skipped",
      REPORT: "skipped",
    }),
    0,
  );
  assert.equal(status(skills, { E2E_NEEDED: "false", SKILLS: "skipped" }), 0);
  assert.equal(
    status(feed, { NEEDED: "false", ERROR_FEED: "skipped", ...noRestore }),
    0,
  );
});

test("Frontend Develop Pass fails when the plan selected checks that were skipped", () => {
  const [verdict] = load("frontend-develop.yml").jobs["frontend-develop-pass"]
    .steps;
  const status = (env) =>
    spawnSync("bash", ["-c", verdict.run], {
      encoding: "utf8",
      env: { ...process.env, ...env },
    }).status;
  assert.equal(
    status({
      CHANGES: "success",
      FRONTEND: "true",
      QUALITY: "skipped",
      VITEST: "skipped",
      COUNT: "skipped",
      BUILD: "skipped",
    }),
    1,
  );
  // Every check ran and passed, or nothing was selected: this step passes as
  // before (on a draft the draft step still fails the gate).
  assert.equal(
    status({
      CHANGES: "success",
      FRONTEND: "true",
      QUALITY: "success",
      VITEST: "success",
      COUNT: "success",
      BUILD: "success",
    }),
    0,
  );
  assert.equal(
    status({
      CHANGES: "success",
      FRONTEND: "false",
      QUALITY: "skipped",
      VITEST: "skipped",
      COUNT: "skipped",
      BUILD: "skipped",
    }),
    0,
  );
});
