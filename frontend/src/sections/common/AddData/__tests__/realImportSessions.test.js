// The Add data sheet's sessions bodies on the served imports route. Green
// once DSX regenerates the frontend contract from swagger-replace.json
// (Source.kind "sessions" and Source.session_ids); the traces bodies are
// pinned in realImportBodies.test.js.
import { describe, expect, it } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  droppedNestedFields,
  strictViolations,
  unknownFields,
} from "src/api/contracts/strictBody";
import { IMPORTS_PATH, realCommitBody, realImportBody } from "../mappingModel";

const PROJECT = "8e000000-0000-4000-8000-000000000001";
const DATASET = "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06";
const PREVIEW = "9a000000-0000-4000-8000-000000000001";
const KEY = "9b000000-0000-4000-8000-000000000001";
const SESSIONS = ["chat-1052", "chat-1053"];

const state = (extra = {}) => ({
  sourceKind: "sessions",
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

function expectAccepted(body) {
  const result = validateContractedRequestConfig({
    method: "post",
    url: IMPORTS_PATH,
    data: body,
  });
  expect(result.error?.message ?? null, JSON.stringify(body)).toBeNull();
  expect(result).toMatchObject({ ok: true });
  expect(result.skipped).toBeFalsy();
  expect(unknownFields(body, "ImportRequest")).toEqual([]);
  expect(droppedNestedFields(body, "ImportRequest")).toEqual([]);
  expect(strictViolations("post", IMPORTS_PATH, body)).toEqual([]);
}

const sessionBodies = () => [
  realImportBody(state()),
  realImportBody(state({ sessionIds: SESSIONS })),
  realImportBody(state({ resolution: "Fail", failing: SESSIONS })),
];

describe("Add data sessions on the served imports route", () => {
  it("previews and commits sessions with declared fields only", () => {
    expect(realImportBody(state())).toEqual({
      source: { kind: "sessions", project_id: PROJECT },
      target: { dataset_id: DATASET },
      shape: "row",
      mapping: [],
      expected: "empty",
      dedupe: "none",
    });
    expect(sessionBodies()[2].source.session_ids).toEqual(SESSIONS);
    sessionBodies().forEach((body) => {
      expectAccepted({ ...body, op: "preview" });
      const commit = realCommitBody(body, {
        previewId: PREVIEW,
        idempotencyKey: KEY,
        tempIds: ["0", "1"],
      });
      expectAccepted({ ...commit, op: "commit" });
    });
  });
});
