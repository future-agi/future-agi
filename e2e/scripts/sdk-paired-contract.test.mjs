import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import YAML from "yaml";

// The futureagi-sdk live suites take "which Skills cases are required" from the product contract
// this run is paired with and from the stack's effective Skills enablement (TH-11018). Every step
// that runs them must export both, so a workflow or stack-profile change cannot drop them silently.
const workflow = YAML.parse(readFileSync(new URL("../../.github/workflows/e2e-ci.yml", import.meta.url), "utf8"));
const steps = Object.values(workflow.jobs).flatMap((job) => job.steps || []);
const suites = steps.filter((step) => /SDK live suite$/.test(step.name || ""));

test("both SDK live suites export the paired contract and the stack's Skills enablement", () => {
  assert.deepEqual(suites.map((step) => step.name), ["Python SDK live suite", "TypeScript SDK live suite"]);
  for (const step of suites) {
    assert.equal(step.env.FI_E2E_REQUIRED, "1", step.name);
    assert.equal(step.env.FI_PAIRED_PRODUCT_CONTRACT, "${{ github.workspace }}/api_contracts/openapi/swagger.json", step.name);
    assert.equal(step.env.FI_PAIRED_SKILLS_ENABLED, "${{ steps.skills-enablement.outputs.enabled }}", step.name);
  }
});

test("enablement is read from the running backend of either stack and fails closed", () => {
  const read = steps.find((step) => step.id === "skills-enablement");
  assert.ok(read, "the Skills enablement step exists");
  assert.ok(steps.indexOf(read) < steps.indexOf(suites[0]), "it runs before the suites");
  assert.equal(read.if, suites[0].if, "it runs whenever the suites run");
  assert.match(read.run, /service=backend/);
  assert.match(read.run, /\[ "\$E2E_STACK" = standalone \] && service=app/);
  // A settings read through django.setup(), never a management command the startup guard refuses.
  assert.match(read.run, /bin\/e2e compose exec -T "\$service" python -c/);
  assert.match(read.run, /django\.setup\(\)/);
  const commands = read.run.split("\n").filter((line) => !line.trim().startsWith("#")).join("\n");
  assert.doesNotMatch(commands, /manage\.py/);
  assert.match(read.run, /SKILLS_CONTEXT_CONSUMPTION_ENABLED/);
  assert.match(read.run, /::error::Could not read SKILLS_CONTEXT_CONSUMPTION_ENABLED/);
  assert.match(read.run, /exit 1/);
});

test("Python SDK xdist call-aggregator plugin preserves catalog completeness across workers", () => {
  execFileSync(
    "python3",
    [
      "-I",
      "-B",
      fileURLToPath(new URL("./test_pytest_sdk_xdist_calls.py", import.meta.url)),
    ],
    { stdio: "inherit" },
  );
  const pySuite = suites.find((step) => step.id === "sdk-python");
  assert.ok(pySuite, "sdk-python step exists");
  assert.match(pySuite.run, /FI_SDK_CALLS_MODE=record pytest .*-p pytest_sdk_xdist_calls/);
  assert.match(pySuite.run, /FI_SDK_CALLS_MODE=verify pytest .*-p pytest_sdk_xdist_calls/);
});
