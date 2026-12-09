// The Add data sheet's live source counts and its pinned-sessions check are
// sent as these bodies (AddDataSheet.jsx useSourceCount / failNamesQ). Each
// must be a request the served Observe source preview accepts: the imports
// route has no count (its estimate is always null) and refuses count_only,
// sample, a "sessions" source and a target without dataset_id.
import { describe, expect, it } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  droppedNestedFields,
  strictViolations,
  unknownFields,
} from "src/api/contracts/strictBody";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import {
  IMPORTS_PATH,
  SOURCE_PREVIEW_MAX_IDS,
  SOURCE_PREVIEW_PATH,
  failingSessionsBody,
  importBody,
  sourceCountBody,
  sourceCountOf,
} from "../mappingModel";

const PROJECT = "8e000000-0000-4000-8000-000000000001";
const DATASET = "d5a1e7c2-0b3f-4a8d-9e61-1c2b3a4d5e06";
const SESSIONS = ["session-a", "session-b"];

const sheetBodies = () => [
  sourceCountBody({
    sourceKind: "sessions",
    projectId: PROJECT,
    resolution: "Fail",
  }),
  sourceCountBody({
    sourceKind: "sessions",
    projectId: PROJECT,
    resolution: "any",
  }),
  sourceCountBody({
    sourceKind: "traces",
    projectId: PROJECT,
    resolution: "Fail",
  }),
  sourceCountBody({ sourceKind: "traces", projectId: PROJECT }),
  failingSessionsBody({ projectId: PROJECT, sessionIds: SESSIONS }),
];

describe("Add data source counts", () => {
  it("reads the source preview, not the imports route", () => {
    expect(SOURCE_PREVIEW_PATH).toBe("/tracer/dataset/preview_sources/");
    expect(SOURCE_PREVIEW_PATH).not.toBe(IMPORTS_PATH);
  });

  it("sends only bodies the source preview contract accepts", () => {
    sheetBodies().forEach((body) => {
      const config = { method: "post", url: SOURCE_PREVIEW_PATH, data: body };
      const result = validateContractedRequestConfig(config);
      expect(result.error?.message ?? null, JSON.stringify(body)).toBeNull();
      expect(result).toMatchObject({ ok: true });
      expect(result.skipped).toBeFalsy();
      expect(unknownFields(body, "DatasetSourcePreview")).toEqual([]);
      expect(droppedNestedFields(body, "DatasetSourcePreview")).toEqual([]);
      expect(strictViolations("post", SOURCE_PREVIEW_PATH, body)).toEqual([]);
      ["count_only", "sample", "target", "window", "include"].forEach((key) =>
        expect(body).not.toHaveProperty(key),
      );
    });
  });

  it("counts failures only when the filter says Resolution = Fail", () => {
    // The server defaults failures_only to true, so "any" must send false.
    expect(
      sourceCountBody({
        sourceKind: "sessions",
        projectId: PROJECT,
        resolution: "Fail",
      }),
    ).toEqual({
      project: PROJECT,
      source_kind: "sessions",
      failures_only: true,
    });
    expect(
      sourceCountBody({
        sourceKind: "sessions",
        projectId: PROJECT,
        resolution: "any",
      }),
    ).toEqual({
      project: PROJECT,
      source_kind: "sessions",
      failures_only: false,
    });
    expect(
      sourceCountBody({ sourceKind: "traces", projectId: PROJECT }),
    ).toEqual({
      project: PROJECT,
      source_kind: "traces",
      failures_only: false,
    });
  });

  it("checks exactly the pinned sessions for failures", () => {
    expect(
      failingSessionsBody({ projectId: PROJECT, sessionIds: SESSIONS }),
    ).toEqual({
      project: PROJECT,
      source_kind: "sessions",
      failures_only: true,
      session_ids: SESSIONS,
    });
    expect(failingSessionsBody({ projectId: PROJECT, sessionIds: [] })).toBe(
      null,
    );
    const many = Array.from(
      { length: SOURCE_PREVIEW_MAX_IDS + 1 },
      (_, i) => `session-${i}`,
    );
    expect(failingSessionsBody({ projectId: PROJECT, sessionIds: many })).toBe(
      null,
    );
  });

  it("counts distinct sessions or traces and never a capped preview", () => {
    const items = [
      { span_id: "s1", trace_id: "t1", session_id: "a" },
      { span_id: "s2", trace_id: "t2", session_id: "a" },
      { span_id: "s3", trace_id: "t3", session_id: null },
    ];
    expect(sourceCountOf({ items, limited: false }, "sessions")).toBe(1);
    expect(sourceCountOf({ items, limited: false }, "traces")).toBe(3);
    expect(sourceCountOf({ items: [], limited: false }, "traces")).toBe(0);
    expect(sourceCountOf({ items, limited: true }, "traces")).toBeNull();
    expect(sourceCountOf(undefined, "sessions")).toBeNull();
  });

  it("claims the backend-served imports surface while still rejecting the legacy prototype IM1 body", () => {
    // A real build sends the served body (realImportBody, pinned in
    // realImportBodies.test.js). The prototype's IM1 body stays refused, so it
    // must never reach the served route.
    const body = {
      ...importBody({
        sourceKind: "sessions",
        projectId: PROJECT,
        shapeId: "conversation",
        target: { dataset_id: DATASET },
      }),
      op: "preview",
    };
    const result = validateContractedRequestConfig({
      method: "post",
      url: IMPORTS_PATH,
      data: body,
    });
    expect(result.ok).toBe(false);
    expect(madeRealSurfaceIds().has("dataset.imports.sources")).toBe(true);
  });
});
