import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, it } from "vitest";
import { catalogEntry } from "../catalog";
import { harnessScript } from "../snippets/harness";

const args = {
  entry: catalogEntry("claude_code"),
  ids: {
    datasetId: "d0000000-0000-4000-8000-000000000001",
    experimentId: "e0000000-0000-4000-8000-000000000002",
    runId: "a0000000-0000-4000-8000-000000000003",
    inputColumn: "question",
    tries: 2,
  },
};

it("keeps the live API harness fixture identical to generated Python", () => {
  const fixture = resolve(
    dirname(fileURLToPath(import.meta.url)),
    "../../../../../../futureagi/model_hub/tests/fixtures/your_code_runner_harness.py",
  );
  expect(readFileSync(fixture, "utf8")).toBe(harnessScript(args));
});
