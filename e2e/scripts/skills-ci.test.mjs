// The Skills cohort jobs in e2e-ci.yml build and boot exactly as the ordinary
// legs do. actionlint 1.7.7 predates YAML aliases, so they carry explicit copies
// of the shared steps; this keeps the copies identical to the ordinary leg's.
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
const jobs = workflow.jobs;
const key = (step) => step.name ?? step.uses;

const SHARED = [
  "actions/checkout@v4",
  "Tag for the images built below",
  "Reclaim runner disk",
  "Pull pinned BuildKit image (mirror, then Docker Hub)",
  "docker/setup-buildx-action@v3",
  "ghcr login for read-only cache imports",
  "Place this run's verified lock wheels in the backend build context",
  "Point the stack at the built images",
  "Prepare public host status directory",
  "Prefetch vendor images",
  "Build the stack images from PR code",
  "Delete the private registry config",
  "Add E2E-only fixtures and telemetry isolation to backend image",
  "Select the source-built executor in both stacks",
  "Add local editor assets to the E2E frontend",
  "Assemble futureagi/standalone from those images",
  "Drop the buildkit copy of the built images",
  "actions/setup-node@v4",
  "Install harness",
  "Restore Playwright browser cache",
  "Install Chromium",
  "Await the vendor image prefetch",
];

test("both cohort jobs run the same steps", () => {
  assert.deepEqual(jobs["campaign-executor"].steps, jobs.skills.steps);
});

test("every shared step is a byte-for-byte copy of the ordinary leg's", () => {
  const ordinary = jobs.e2e.steps;
  for (const name of SHARED) {
    const expected = ordinary.filter((step) => key(step) === name);
    const actual = jobs.skills.steps.filter((step) => key(step) === name);
    assert.equal(expected.length, 1, `ordinary leg: ${name}`);
    assert.equal(actual.length, 1, `cohort job: ${name}`);
    assert.deepEqual(actual[0], expected[0], name);
  }
  // Same relative order as the ordinary leg.
  const order = (steps) =>
    steps.map(key).filter((name) => SHARED.includes(name));
  assert.deepEqual(
    order(jobs.skills.steps),
    order(jobs.e2e.steps).filter((name, i, all) => all.indexOf(name) === i),
  );
});

test("cohort-only and ordinary-only steps stay where they belong", () => {
  const cohort = jobs.skills.steps.map(key);
  for (const name of [
    "Verify package-producing job completed",
    "Prepare verified Skills clients before stack boot",
    "Run the Skills cohort",
    "Upload Skills execution receipt",
  ]) {
    assert.ok(cohort.includes(name), name);
  }
  // The cohorts build the frontend with the Skills trace UI through the shared bake step: only
  // their job env sets VITE_SKILL_TRACES, which docker-bake.hcl passes to the frontend build.
  // The ordinary leg keeps the production default (frontend/Dockerfile: ARG VITE_SKILL_TRACES=off).
  for (const id of ["skills", "campaign-executor"])
    assert.equal(jobs[id].env.VITE_SKILL_TRACES, "on", id);
  for (const id of ["e2e", "report"])
    assert.equal(jobs[id].env?.VITE_SKILL_TRACES, undefined, id);
  const hcl = readFileSync(
    new URL("../stack/docker-bake.hcl", import.meta.url),
    "utf8",
  );
  assert.match(hcl, /^variable "VITE_SKILL_TRACES" \{\n {2}default = ""\n\}$/m);
  const frontend = hcl.match(/^target "frontend" \{([\s\S]*?)^\}/m)[1];
  assert.match(
    frontend,
    /VITE_SKILL_TRACES += VITE_SKILL_TRACES != "" \? VITE_SKILL_TRACES : null/,
  );
  // The ordinary leg builds the frontend with the Insights hub through the same bake step, so
  // the hub flows run there. The cohorts and the report job leave it unset (Dockerfile default off).
  assert.equal(jobs.e2e.env.VITE_INSIGHTS_HUB, "on");
  for (const id of ["skills", "campaign-executor", "report"])
    assert.equal(jobs[id].env?.VITE_INSIGHTS_HUB, undefined, id);
  assert.match(hcl, /^variable "VITE_INSIGHTS_HUB" \{\n {2}default = ""\n\}$/m);
  assert.match(
    frontend,
    /VITE_INSIGHTS_HUB += VITE_INSIGHTS_HUB != "" \? VITE_INSIGHTS_HUB : null/,
  );
  // The Topics tab and its explore views follow the same path: on for the ordinary leg, unset
  // elsewhere. The explore views need the tab, so both flags are pinned together.
  for (const flag of ["VITE_TOPICS_TAB", "VITE_TOPICS_EXPLORE"]) {
    assert.equal(jobs.e2e.env[flag], "on", flag);
    for (const id of ["skills", "campaign-executor", "report"])
      assert.equal(jobs[id].env?.[flag], undefined, `${id} ${flag}`);
    assert.match(
      hcl,
      new RegExp(`^variable "${flag}" \\{\\n {2}default = ""\\n\\}$`, "m"),
    );
    assert.match(
      frontend,
      new RegExp(`${flag} += ${flag} != "" \\? ${flag} : null`),
    );
  }
  // Production builds keep every hub flag off: the frontend build stage declares the defaults.
  const dockerfile = readFileSync(
    new URL("../../frontend/Dockerfile", import.meta.url),
    "utf8",
  );
  for (const flag of [
    "VITE_INSIGHTS_HUB",
    "VITE_TOPICS_TAB",
    "VITE_TOPICS_EXPLORE",
  ]) {
    assert.match(dockerfile, new RegExp(`^ARG ${flag}=off$`, "m"), flag);
  }
  // The hub build's bundle layer is cached under its own tag, so :frontend keeps the Dockerfile defaults
  // that release-images.yml and standalone-ci.yml read.
  assert.match(
    frontend,
    /VITE_INSIGHTS_HUB == "on" \? \["type=registry,ref=\$\{CACHE_REPO\}:frontend-insights-hub"\] : \[\]/,
  );
  const cacheRows = parse(
    readFileSync(
      new URL("../../.github/workflows/e2e-cache.yml", import.meta.url),
      "utf8",
    ),
  ).jobs.publish.strategy.matrix.include;
  assert.equal(cacheRows.find((row) => row.tag === "frontend").args, undefined);
  // The flag-on tag is warmed with every flag the ordinary leg sets, so its bundle layer matches.
  assert.equal(
    cacheRows.find((row) => row.tag === "frontend-insights-hub").args,
    "VITE_INSIGHTS_HUB=on\nVITE_TOPICS_TAB=on\nVITE_TOPICS_EXPLORE=on",
  );
  assert.ok(
    !cohort.some(
      (name) => /^Build .* image/.test(name) && !SHARED.includes(name),
    ),
    "cohorts build only through the shared bake",
  );
  for (const name of [
    "Install the local SAML IdP's dependencies",
    "Start Redis diagnostics",
    "Upload blob report",
    "Resolve the futureagi-sdk ref",
    "Record the once-per-stack steps",
    "Dump stack state on failure",
  ]) {
    assert.ok(!cohort.includes(name), name);
  }
  assert.equal(jobs.e2e.env.SKILLS_COHORT, "ordinary");
  assert.equal(jobs.report.env.SKILLS_COHORT, "ordinary");
  assert.equal(jobs.skills.env.SKILLS_COHORT, "${{ matrix.cohort }}");
});

test("failed cohorts upload only short-retention failure screenshots", () => {
  const upload = jobs.skills.steps.find(
    (step) => step.name === "Upload redacted Skills failure screenshots",
  );
  assert.equal(
    upload.if,
    "${{ !cancelled() && steps.suite.outcome == 'failure' && steps.suite.outputs.screenshots != '' }}",
  );
  assert.equal(
    upload.with.path,
    "${{ steps.suite.outputs.screenshots }}/*.png",
  );
  assert.equal(upload.with["retention-days"], 3);
});

test("the hosted cohorts are exactly the manifest's, and a merge group starts them all at once", () => {
  const manifest = JSON.parse(
    readFileSync(new URL("./skills-coverage.json", import.meta.url), "utf8"),
  );
  // The registered journeys and the private harnesses run on the journeys worker, not here.
  const elsewhere = (name) =>
    name.startsWith("campaign-registered-") ||
    ["registered-recovery", "private-harnesses"].includes(name);
  const hosted = [
    ...jobs.skills.strategy.matrix.include,
    ...jobs["campaign-executor"].strategy.matrix.include,
  ].map((row) => row.cohort);
  assert.equal(new Set(hosted).size, hosted.length);
  assert.deepEqual(
    [...hosted].sort(),
    Object.keys(manifest)
      .filter((name) => !elsewhere(name))
      .sort(),
  );
  // A cohort beyond the cap would wait for a free slot and add its whole run to the queue's wall time.
  const cohorts = jobs.skills.strategy.matrix.include.length;
  // Pull requests and pushes: E2E_SKILLS_MAX_PARALLEL when it is 1 to the cohort count, else half.
  const allowed = JSON.stringify(
    Array.from({ length: cohorts }, (_, i) => String(i + 1)),
  );
  assert.equal(
    jobs.skills.strategy["max-parallel"],
    `\${{ github.event_name == 'merge_group' && ${cohorts} || contains(fromJSON('${allowed}'), vars.E2E_SKILLS_MAX_PARALLEL) && fromJSON(vars.E2E_SKILLS_MAX_PARALLEL) || ${Math.ceil(cohorts / 2)} }}`,
  );
});
