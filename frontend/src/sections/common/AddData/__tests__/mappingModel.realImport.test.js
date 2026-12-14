import { describe, expect, it } from "vitest";

import {
  importBody,
  previewSourceLabel,
  realImportBody,
  realImportProblem,
} from "../mappingModel";

// OME-1508: From production traces can create a new dataset, skips sessions
// and traces the dataset already holds, and shows each row's source id.
const base = {
  sourceKind: "sessions",
  projectId: "p-1",
  sessionIds: ["s-1"],
  resolution: "Any",
  overrides: {},
  expected: "empty",
};

describe("From production traces: New dataset target", () => {
  it("is enabled for a session source once the new dataset has a name", () => {
    expect(
      realImportProblem({ ...base, target: { new: { name: "" } } }),
    ).toMatch(/name a new dataset/);
    const state = {
      ...base,
      target: { new: { name: " Support sessions ", kind: "conversations" } },
    };
    expect(realImportProblem(state)).toBeNull();
    const body = realImportBody(state);
    expect(body.target).toEqual({
      new: { name: "Support sessions", kind: "conversations" },
    });
    expect(body.source).toEqual({
      kind: "sessions",
      project_id: "p-1",
      session_ids: ["s-1"],
    });
  });

  it("posts target.new for a trace source too", () => {
    const body = realImportBody({
      ...base,
      sourceKind: "traces",
      sessionIds: undefined,
      traceIds: ["t-1"],
      target: { new: { name: "Traces" } },
    });
    expect(body.target).toEqual({ new: { name: "Traces", kind: "rows" } });
    expect(body.dedupe).toBe("source_trace_id");
  });

  it("prefers an existing dataset over a new one", () => {
    const body = realImportBody({
      ...base,
      datasetId: "d-1",
      target: { new: { name: "ignored" } },
    });
    expect(body.target).toEqual({ dataset_id: "d-1" });
  });
});

describe("From production traces: dedupe", () => {
  it("skips re-imported sessions and traces instead of sending none", () => {
    expect(realImportBody({ ...base, datasetId: "d-1" }).dedupe).toBe(
      "source_session_id",
    );
    expect(
      realImportBody({ ...base, datasetId: "d-1", dedupe: false }).dedupe,
    ).toBe("none");
    expect(
      importBody({
        sourceKind: "sessions",
        projectId: "p-1",
        sessionIds: ["s"],
      }).dedupe,
    ).toBe("source_session_id");
  });
});

describe("From production traces: preview source id", () => {
  it("names the trace, else the session, each row came from", () => {
    expect(previewSourceLabel({ trace_id: "t-1", session_id: "s-1" })).toBe(
      "Trace t-1",
    );
    expect(previewSourceLabel({ session_id: "s-1" })).toBe("Session s-1");
    expect(previewSourceLabel({ cells: {} })).toBeNull();
  });
});
