// The Your code (SDK / CLI) runner tells the user's machine where to read and
// upload a run's results. Every model-hub path it names (the Python and the
// TypeScript runner, and the upload line shown above them) must be a route the
// backend registers, or the upload is a 404 on the user's machine.
import { describe, expect, it } from "vitest";
import { API_SURFACE_CONTRACT } from "src/api/contracts/api-surface.generated";
import { FRAMEWORKS } from "../catalogEntries";
import { traceUploadScript } from "../snippets/python";
import { traceUploadScriptTs } from "../snippets/typescript";
import { UPLOAD_HEADER } from "../snippets/lines";

const IDS = {
  datasetId: "d0000000-0000-4000-8000-000000000101",
  datasetName: "Runner routes",
  experimentId: "e0000000-0000-4000-8000-000000000102",
  runId: "a0000000-0000-4000-8000-000000000103",
  runLabel: "#1",
  inputColumn: "question",
  tries: 1,
  agentName: "my_agent",
  keys: { apiKey: "fi_test_placeholder", secretKey: "fs_test_placeholder" },
};

const registered = new Set(
  Object.values(API_SURFACE_CONTRACT.groups).flatMap((group) =>
    Object.keys(group).map((path) => path.replace(/\{[^}]+\}/g, "{}")),
  ),
);

// Join the string pieces a long URL is split into (Python adjacent f-strings,
// TypeScript `a` + `b`), then collect every model-hub path with its ids
// reduced to {}.
function advertisedPaths(src) {
  const joined = src
    .replace(/"\s*\n\s*f?"/g, "")
    .replace(/`\s*\+\s*\n\s*`/g, "");
  const found = joined.match(/\/model-hub\/[^\s"'`]*/g) ?? [];
  return [
    ...new Set(
      found.map((p) =>
        p
          .replace(/\$?\{[^}]+\}/g, "{}")
          .replace(/[),.;]+$/, "")
          .replace(/\?.*$/, ""),
      ),
    ),
  ];
}

const pyEntries = FRAMEWORKS.filter((e) => e.languages.includes("python"));
const tsEntries = FRAMEWORKS.filter((e) => e.languages.includes("typescript"));

describe("Your code runner: advertised routes are registered", () => {
  it("has runners to check", () => {
    expect(pyEntries.length).toBeGreaterThan(0);
    expect(tsEntries.length).toBeGreaterThan(0);
  });

  it.each(pyEntries.map((e) => [e.id, e]))(
    "run_and_upload.py for %s names only registered model-hub routes",
    (_id, entry) => {
      const paths = advertisedPaths(traceUploadScript({ entry, ids: IDS }));
      expect(paths.length).toBeGreaterThan(0);
      paths.forEach((p) => expect(registered.has(p), p).toBe(true));
    },
  );

  it.each(tsEntries.map((e) => [e.id, e]))(
    "run_and_upload.ts for %s names only registered model-hub routes",
    (_id, entry) => {
      const paths = advertisedPaths(traceUploadScriptTs({ entry, ids: IDS }));
      expect(paths.length).toBeGreaterThan(0);
      paths.forEach((p) => expect(registered.has(p), p).toBe(true));
    },
  );

  it("the upload line above the runner names a registered route", () => {
    const paths = advertisedPaths(UPLOAD_HEADER);
    expect(paths.length).toBeGreaterThan(0);
    paths.forEach((p) => expect(registered.has(p), p).toBe(true));
  });
});

// The run's trace list joins a trace to its run, example and try through
// these root span attributes (futureagi/model_hub/services/
// experiment_run_traces.py RUN_ID_ATTRIBUTE, EXAMPLE_ATTRIBUTE,
// TRIAL_ATTRIBUTE); without them run detail lists none of the run's traces.
describe("Your code runner: spans name the run, example and try", () => {
  const JOIN = [
    "fi.experiment.run_id",
    "fi.experiment.example_id",
    "fi.experiment.trial",
  ];
  it.each([
    ["run_and_upload.py", traceUploadScript({ entry: pyEntries[0], ids: IDS })],
    [
      "run_and_upload.ts",
      traceUploadScriptTs({ entry: tsEntries[0], ids: IDS }),
    ],
  ])("%s sets every attribute the trace list joins on", (_name, file) => {
    JOIN.forEach((key) => expect(file).toContain(`"${key}"`));
  });
});
