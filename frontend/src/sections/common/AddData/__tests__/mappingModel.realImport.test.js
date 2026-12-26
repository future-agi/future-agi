import { describe, expect, it } from "vitest";

import {
  importBody,
  previewSourceLabel,
  realDedupeFor,
  realImportBody,
  realImportProblem,
  realNewTargetOf,
} from "../mappingModel";

const base = {
  sourceKind: "sessions",
  projectId: "p-1",
  sessionIds: ["s-1"],
  resolution: "Any",
  overrides: {},
  expected: "empty",
};

describe("Production import: New dataset target", () => {
  it("enables target.new for sessions once the new dataset has a name", () => {
    expect(
      realImportProblem({ ...base, target: { new: { name: "" } } }),
    ).toMatch(/name a new dataset/);
    expect(realNewTargetOf({ target: { new: { name: "   " } } })).toBeNull();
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
    expect(body.dedupe).toBe("source_session_id");
  });

  it("posts target.new and source_trace_id dedupe for traces", () => {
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

  it("prefers an existing dataset over a new target", () => {
    const body = realImportBody({
      ...base,
      datasetId: "d-1",
      target: { new: { name: "ignored" } },
    });
    expect(body.target).toEqual({ dataset_id: "d-1" });
  });
});

describe("Production import: dedupe", () => {
  it("sends source_session_id / source_trace_id by default and none when opted out", () => {
    expect(realDedupeFor("sessions", true)).toBe("source_session_id");
    expect(realDedupeFor("traces", true)).toBe("source_trace_id");
    expect(realDedupeFor("sessions", false)).toBe("none");
    expect(realDedupeFor("traces", false)).toBe("none");

    expect(realImportBody({ ...base, datasetId: "d-1" }).dedupe).toBe(
      "source_session_id",
    );
    expect(
      realImportBody({ ...base, datasetId: "d-1", dedupe: false }).dedupe,
    ).toBe("none");
    expect(
      realImportBody({
        ...base,
        sourceKind: "traces",
        sessionIds: undefined,
        traceIds: ["t-1"],
        datasetId: "d-1",
      }).dedupe,
    ).toBe("source_trace_id");
    expect(
      realImportBody({
        ...base,
        sourceKind: "traces",
        sessionIds: undefined,
        traceIds: ["t-1"],
        datasetId: "d-1",
        dedupe: false,
      }).dedupe,
    ).toBe("none");
    expect(
      importBody({
        sourceKind: "sessions",
        projectId: "p-1",
        sessionIds: ["s"],
      }).dedupe,
    ).toBe("source_session_id");
    expect(
      importBody({
        sourceKind: "sessions",
        projectId: "p-1",
        sessionIds: ["s"],
        dedupe: false,
      }).dedupe,
    ).toBe("none");
  });
});

describe("Production import: preview source label", () => {
  it("names the trace, else the session, each row came from", () => {
    expect(previewSourceLabel({ trace_id: "t-1", session_id: "s-1" })).toBe(
      "Trace t-1",
    );
    expect(previewSourceLabel({ session_id: "s-1" })).toBe("Session s-1");
    expect(previewSourceLabel({ cells: {} })).toBeNull();
  });
});
