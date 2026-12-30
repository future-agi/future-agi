import { describe, expect, it } from "vitest";

import {
  conversationSummary,
  importBody,
  openingMessage,
  previewSourceLabel,
  realDedupeFor,
  realImportBody,
  realImportProblem,
  realNewTargetOf,
  realPreviewKey,
  realWindowBody,
  realWindowOf,
  sourceCountBody,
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

describe("Production import: window", () => {
  const unpinned = { ...base, sessionIds: [], datasetId: "d-1" };

  it("sends the picked window only when nothing is pinned, and never the default", () => {
    expect(realImportBody(unpinned).source).toEqual({
      kind: "sessions",
      project_id: "p-1",
    });
    expect(realImportBody({ ...unpinned, window: "7d" }).source).toEqual({
      kind: "sessions",
      project_id: "p-1",
    });
    expect(realImportBody({ ...unpinned, window: "30d" }).source).toEqual({
      kind: "sessions",
      project_id: "p-1",
      window: "30d",
    });
    // Pinned sessions are read wherever they are.
    expect(
      realImportBody({ ...base, datasetId: "d-1", window: "30d" }).source,
    ).toEqual({ kind: "sessions", project_id: "p-1", session_ids: ["s-1"] });
  });

  it("reads only the windows the routes serve", () => {
    expect(realWindowOf("24h")).toBe("24h");
    expect(realWindowOf(null)).toBe("7d");
    expect(realWindowOf({ from: "2026-12-01", to: "2026-12-05" })).toBe("7d");
    expect(realWindowBody("14d")).toEqual({ window: "14d" });
    expect(realWindowBody("7d")).toEqual({});
    expect(realWindowBody("90d")).toEqual({});
  });

  it("counts on the same window, and names it when nothing failed", () => {
    expect(
      sourceCountBody({
        sourceKind: "traces",
        projectId: "p-1",
        resolution: "Fail",
        window: "30d",
      }),
    ).toEqual({
      project: "p-1",
      source_kind: "traces",
      failures_only: true,
      window: "30d",
    });
    expect(
      sourceCountBody({ sourceKind: "sessions", projectId: "p-1" }),
    ).toEqual({ project: "p-1", source_kind: "sessions", failures_only: false });
    const failed = { ...unpinned, resolution: "Fail", failing: [] };
    expect(realImportProblem(failed)).toBe(
      "No failing sessions in the last 7 days.",
    );
    expect(realImportProblem({ ...failed, window: "30d" })).toBe(
      "No failing sessions in the last 30 days.",
    );
  });
});

describe("Production import: preview key", () => {
  it("ignores the new dataset's name and nothing else", () => {
    const body = (name, extra = {}) =>
      realImportBody({
        ...base,
        target: { new: { name, kind: "conversations" } },
        ...extra,
      });
    expect(realPreviewKey(body("First"))).toBe(realPreviewKey(body("Second")));
    expect(realPreviewKey(body("First"))).not.toBe(
      realPreviewKey(body("First", { sessionIds: ["s-2"] })),
    );
    const existing = realImportBody({ ...base, datasetId: "d-1" });
    expect(realPreviewKey(existing)).toBe(JSON.stringify(existing));
    expect(realPreviewKey(null)).toBe("null");
  });
});

describe("Production import: an imported session's turns", () => {
  const conversation = {
    turns: [
      { input: { input: "Where is my refund?" }, output: "Let me check." },
      { input: "Any news?", output: "It was sent on Monday." },
    ],
  };

  it("reads what the customer said from {input, output} turns", () => {
    expect(openingMessage(conversation)).toBe("Where is my refund?");
    expect(conversationSummary(conversation).text).toBe(
      '2 turns · 0 tool calls · ends: "Any news?"',
    );
  });

  it("still reads {role, content} turns", () => {
    const chat = {
      turns: [
        { role: "agent", content: "Hello" },
        { role: "customer", content: "Hi, I need help" },
      ],
    };
    expect(openingMessage(chat)).toBe("Hi, I need help");
    expect(conversationSummary(chat).ends).toBe("Hi, I need help");
  });
});
