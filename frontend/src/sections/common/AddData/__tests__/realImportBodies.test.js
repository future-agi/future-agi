// The Add data sheet on the real backend sends these bodies to the served
// imports route (AddDataSheet.jsx: the preview, the commit and the saved
// source). Each must be a request ImportRequestSerializer and
// SourceCreateSerializer accept: only declared fields, dedupe "none", a
// target with dataset_id, and a commit that replays the previewed body.
import { describe, expect, it } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  droppedNestedFields,
  strictViolations,
  unknownFields,
} from "src/api/contracts/strictBody";
import {
  IMPORTS_PATH,
  REAL_IMPORT_MAX_ITEMS,
  realCommitBody,
  realImportBody,
  realImportProblem,
  realMappingBody,
  realSavedSourceBody,
  sourceCountOf,
  sourceIdsOf,
} from "../mappingModel";

const PROJECT = "8e000000-0000-4000-8000-000000000001";
const DATASET = "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06";
const PREVIEW = "9a000000-0000-4000-8000-000000000001";
const KEY = "9b000000-0000-4000-8000-000000000001";
const TRACES = [
  "7f000000-0000-4000-8000-000000000001",
  "7f000000-0000-4000-8000-000000000002",
];
const SOURCES_PATH = `/model-hub/datasets/${DATASET}/sources/`;

const state = (extra = {}) => ({
  sourceKind: "traces",
  projectId: PROJECT,
  datasetId: DATASET,
  sessionIds: [],
  traceIds: [],
  resolution: "any",
  failing: undefined,
  overrides: {},
  expected: "empty",
  ...extra,
});

function expectAccepted(url, body, definition) {
  const result = validateContractedRequestConfig({
    method: "post",
    url,
    data: body,
  });
  expect(result.error?.message ?? null, JSON.stringify(body)).toBeNull();
  expect(result).toMatchObject({ ok: true });
  expect(result.skipped).toBeFalsy();
  expect(unknownFields(body, definition)).toEqual([]);
  expect(droppedNestedFields(body, definition)).toEqual([]);
  expect(strictViolations("post", url, body)).toEqual([]);
}

// What useImportPreview / useImportCommit put on the wire.
const previewWire = (body) => ({ ...body, op: "preview" });
const commitWire = (body) => ({ ...body, op: "commit" });
const commitOf = (body) =>
  realCommitBody(body, {
    previewId: PREVIEW,
    idempotencyKey: KEY,
    tempIds: ["0", "1"],
  });
// Fields of the IM1 spec the served route does not declare.
const UNSERVED = ["filters", "window", "include", "span_filter", "split"];

const traceBodies = () => [
  realImportBody(state()),
  realImportBody(state({ traceIds: TRACES })),
  realImportBody(state({ resolution: "Fail", failing: TRACES })),
  realImportBody(
    state({
      expected: "production_output",
      overrides: { question: { mode: "field", field: "input" } },
    }),
  ),
];

describe("Add data on the served imports route", () => {
  it("previews traces with declared fields only", () => {
    expect(realImportBody(state())).toEqual({
      source: { kind: "traces", project_id: PROJECT },
      target: { dataset_id: DATASET },
      shape: "per_trace",
      granularity: "per_trace",
      mapping: [],
      expected: "empty",
      dedupe: "none",
    });
    traceBodies().forEach((body) => {
      expectAccepted(IMPORTS_PATH, previewWire(body), "ImportRequest");
      [...UNSERVED, "sample"].forEach((key) => {
        expect(body).not.toHaveProperty(key);
        expect(body.source).not.toHaveProperty(key);
      });
    });
  });

  it("commits the previewed body with its preview id, key and temp ids", () => {
    traceBodies().forEach((body) => {
      const commit = commitOf(body);
      expectAccepted(IMPORTS_PATH, commitWire(commit), "ImportRequest");
      // The route compares the replay to the stored preview: nothing else
      // may change.
      const {
        preview_id: previewId,
        idempotency_key: key,
        temp_ids: tempIds,
        ...replayed
      } = commit;
      expect(replayed).toEqual(body);
      expect([previewId, key, tempIds]).toEqual([PREVIEW, KEY, ["0", "1"]]);
      expect(commit).not.toHaveProperty("edits");
    });
  });

  it("saves a traces source the sources route accepts", () => {
    const previewed = realImportBody(state());
    const body = realSavedSourceBody({ name: "Weekly traces", previewed });
    expect(body).toEqual({
      name: "Weekly traces",
      import: previewed,
      window: "7d",
      on_refresh: "append",
    });
    expect(body.import.target).toEqual({ dataset_id: DATASET });
    expectAccepted(SOURCES_PATH, body, "SourceCreate");
  });

  it("maps only fields the served rows carry", () => {
    expect(
      realMappingBody(
        {
          question: { mode: "field", field: "input" },
          answer: { mode: "empty" },
          path: { mode: "path", path: "output.text" },
          opening: { mode: "field", field: "first_customer_message" },
        },
        "traces",
      ),
    ).toEqual([
      { target: "question", from: { field: "input" } },
      { target: "answer", from: { empty: true } },
    ]);
    expect(
      realMappingBody(
        { conversation: { mode: "field", field: "turns" } },
        "sessions",
      ),
    ).toEqual([{ target: "conversation", from: { field: "turns" } }]);
  });

  it("names a reason instead of sending what the route cannot serve", () => {
    const cases = [
      [state({ sourceKind: "queue" }), /annotation queue/],
      [state({ datasetId: null }), /Pick a dataset/],
      [state({ resolution: "Fail" }), /Finding failing traces/],
      [state({ resolution: "Fail", failing: null }), /Too many traces/],
      [state({ resolution: "Fail", failing: [] }), /No failing traces/],
      [
        state({
          sourceKind: "sessions",
          sessionIds: Array.from(
            { length: REAL_IMPORT_MAX_ITEMS + 1 },
            (_, i) => `chat-${i}`,
          ),
        }),
        /Select up to 100 sessions/,
      ],
    ];
    cases.forEach(([s, reason]) => {
      expect(realImportProblem(s)).toMatch(reason);
      expect(realImportBody(s)).toBeNull();
    });
    expect(realImportProblem(state())).toBeNull();
  });

  it("reads the full matching count when the preview is capped", () => {
    const items = [
      { span_id: "s1", trace_id: "t1", session_id: "a" },
      { span_id: "s2", trace_id: "t2", session_id: "a" },
    ];
    expect(
      sourceCountOf({ items, limited: true, matching: 1240 }, "traces"),
    ).toBe(1240);
    expect(
      sourceCountOf({ items, limited: true, matching: null }, "sessions"),
    ).toBeNull();
    expect(sourceIdsOf({ items, limited: false }, "sessions")).toEqual(["a"]);
    expect(sourceIdsOf({ items, limited: false }, "traces")).toEqual([
      "t1",
      "t2",
    ]);
    expect(sourceIdsOf({ items, limited: true }, "traces")).toBeNull();
  });
});
