import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import test from "node:test";
import { parse } from "yaml";

// A pull request that re-enters the merge queue on the same base keeps its queue
// ref (gh-readonly-queue/<branch>/pr-<n>-<base sha>) but gets a new commit. Where
// a workflow's concurrency group is that ref, the new commit's first run must
// supersede the stale run instead of queueing behind it, so cancel-in-progress
// adds a first-attempt merge_group term to the pull request rule. A manual re-run
// (attempt 2+) never cancels, but it joins the same group and can displace a run
// still pending there, so merge-group runs are never re-run by hand.
// Every other merge-group workflow is classified below and never gains it.
const dir = new URL("../../.github/workflows/", import.meta.url);
const flat = (value) =>
  String(value ?? "")
    .replace(/\s+/g, " ")
    .trim();
const SUPERSEDE =
  "${{ github.event_name == 'pull_request' || (github.event_name == 'merge_group' && github.run_attempt == '1') }}";
const BY_REF = [
  "backend-ci.yml",
  "django-support-gate.yml",
  "e2e-ci.yml",
  "sdk-eval-quickstart-gate.yml",
];
// Already cancel on their ref-keyed group.
const CANCEL_ALWAYS = ["python-lint.yml", "python-types.yml"];
// Key merge groups per commit or per run, so a re-entered group never waits:
// their whole group expressions, pinned exactly.
const PER_COMMIT_OR_RUN = {
  "api-contracts.yml":
    "api-contracts-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && format('pr-{0}', github.event.pull_request.number) || format('run-{0}', github.run_id) }}",
  "merge-group-reaper.yml": "cancel-superseded-merge-group",
  "frontend-develop.yml":
    "frontend-develop-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && github.ref || github.event.merge_group.head_sha || github.run_id }}",
  "agentcc-gateway-ci.yml":
    "agentcc-gateway-ci-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && format('pr-{0}', github.event.pull_request.number) || format('run-{0}', github.run_id) }}",
  "omega-gateway-ci.yml":
    "omega-gateway-ci-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && format('pr-{0}', github.event.pull_request.number) || format('run-{0}', github.run_id) }}",
  "omega-engine-gates.yml":
    "omega-engine-gates-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && format('pr-{0}', github.event.pull_request.number) || format('run-{0}', github.run_id) }}",
  "review-patch-id-guard.yml":
    "review-patch-id-guard-${{ github.event_name }}-${{ github.event.pull_request.number || github.run_id }}",
  "docs-declaration.yml":
    "docs-declaration-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.run_attempt == '1' && format('pr-{0}', github.event.pull_request.number) || format('run-{0}', github.run_id) }}",
};
// No concurrency of their own: backend-queue-ci.yml calls backend-ci.yml, whose
// group applies; skills-e2e-journeys.yml is called by e2e-ci.yml, inside its group.
const NO_CONCURRENCY = ["backend-queue-ci.yml", "skills-e2e-journeys.yml"];

const workflows = Object.fromEntries(
  readdirSync(dir)
    .filter((name) => name.endsWith(".yml"))
    .map((name) => [name, parse(readFileSync(new URL(name, dir), "utf8"))]),
);
const triggers = (workflow) => Object.keys(workflow.on ?? workflow[true] ?? {});
// backend-ci.yml has no merge_group trigger of its own: the merge queue calls it
// from backend-queue-ci.yml, so its group is evaluated in the merge group's context.
const inMergeGroups = (name) =>
  triggers(workflows[name]).includes("merge_group") ||
  Object.values(workflows)
    .filter((w) => triggers(w).includes("merge_group"))
    .some((w) =>
      Object.values(w.jobs ?? {}).some(
        (job) => job.uses === `./.github/workflows/${name}`,
      ),
    );

test("workflows keyed on the queue ref let a re-entered group supersede its stale run", () => {
  for (const name of BY_REF) {
    const { concurrency } = workflows[name];
    assert.ok(inMergeGroups(name), `${name} no longer runs in merge groups`);
    assert.match(flat(concurrency.group), /github\.ref/, name);
    assert.equal(concurrency["cancel-in-progress"], SUPERSEDE, name);
  }
});

test("every merge-group workflow is classified, and only the ref-keyed ones cancel merge groups", () => {
  const classified = [
    ...BY_REF,
    ...CANCEL_ALWAYS,
    ...Object.keys(PER_COMMIT_OR_RUN),
    ...NO_CONCURRENCY,
  ];
  const inQueue = Object.keys(workflows).filter(inMergeGroups).sort();
  assert.deepEqual(
    inQueue,
    [...classified].sort(),
    "classify each merge-group workflow here",
  );
  for (const name of CANCEL_ALWAYS)
    assert.equal(workflows[name].concurrency["cancel-in-progress"], true, name);
  for (const [name, group] of Object.entries(PER_COMMIT_OR_RUN)) {
    const { concurrency } = workflows[name];
    assert.equal(flat(concurrency.group), group, name);
    assert.ok(
      !flat(concurrency["cancel-in-progress"]).includes("merge_group"),
      name,
    );
  }
  for (const name of NO_CONCURRENCY)
    assert.equal(workflows[name].concurrency, undefined, name);
});

test("a change to any pinned workflow starts these self-tests", () => {
  const harness = workflows["e2e-harness-selftest.yml"];
  const pinned = [
    ...BY_REF,
    ...CANCEL_ALWAYS,
    ...Object.keys(PER_COMMIT_OR_RUN),
    ...NO_CONCURRENCY,
  ];
  for (const { paths } of [harness.on.pull_request, harness.on.push]) {
    for (const name of pinned)
      assert.ok(paths.includes(`.github/workflows/${name}`), name);
  }
});

test("a change to any workflow file starts the harness self-tests", () => {
  const harness = workflows["e2e-harness-selftest.yml"];
  for (const { paths } of [harness.on.pull_request, harness.on.push]) {
    assert.ok(
      paths.includes(".github/workflows/*.yml"),
      "e2e-harness-selftest.yml must trigger on any .github/workflows/*.yml change",
    );
  }
});
