import { describe, expect, it } from "vitest";

import { DatasetVersionsCreateBody } from "src/generated/api-contracts/api.zod";

import {
  validateContractedRequestConfig,
  validateContractedResponse,
} from "../openapi-contract";
import createdSnapshot from "./fixtures/dataset-snapshot-created.json";
import {
  invalidOperations,
  preservedOperations,
} from "./fixtures/dataset-version-operations";

const validateRuntime = (data) =>
  validateContractedRequestConfig({
    url: "/model-hub/datasets/00000000-0000-0000-0000-000000000001/versions/",
    method: "post",
    data,
  }).ok;

it("accepts the actual 201 empty snapshot response with default blank metadata", () => {
  expect(createdSnapshot.result.description).toBe("");
  expect(createdSnapshot.result.source_revision).toBe("");
  expect(
    validateContractedResponse({
      status: 201,
      data: createdSnapshot,
      config: {
        url: `/model-hub/datasets/${createdSnapshot.result.dataset}/versions/`,
        method: "post",
      },
    }).ok,
  ).toBe(true);
});

describe.each([
  [
    "generated Zod",
    (data) => DatasetVersionsCreateBody.safeParse(data).success,
  ],
  ["runtime OpenAPI", validateRuntime],
])("snapshot %s contract", (_name, accepts) => {
  it.each(["text", 42, false, [], { nested: null }])(
    "accepts JSON input %j",
    (input) => {
      expect(
        accepts({
          items: [
            {
              input,
              expected: null,
              metadata: { nullable: null, score: 1 },
              example_id: null,
              external_id: null,
              source_trace_id: null,
              source_span_id: null,
              legacy_row_id: null,
            },
          ],
          metadata: { tags: ["eval", null] },
          parent_version_id: null,
        }),
      ).toBe(true);
    },
  );

  it.each([
    { base_version_id: null, operations: [] },
    { base_version_id: null, restore_from: { version: 1 } },
  ])("accepts the declared row-change mode %j", (data) => {
    expect(accepts(data)).toBe(true);
  });

  it.each([
    { base_version_id: null },
    { operations: [] },
    { restore_from: { version: 1 } },
    { base_version_id: null, operations: null },
    { base_version_id: null, restore_from: { version: 1 }, metadata: {} },
    { items: [], base_version_id: null, restore_from: { version: 1 } },
    { base_version_id: null, operations: [], restore_from: { version: 1 } },
    { items: [], base_version_id: null, operations: [] },
    { base_version_id: null, operations: [], metadata: {} },
    { base_version_id: null, operations: [], organization: "caller" },
    {
      base_version_id: null,
      restore_from: { version: 1 },
      organization: "caller",
    },
    { base_version_id: null, restore_from: null },
    {},
    { items: [{}] },
    { items: [{ input: null }] },
    { items: [{ input: undefined }] },
    { items: [{ input: "ok", created_by: "caller" }] },
    { items: [], organization: "caller" },
    { items: [{ input: "ok", metadata: [] }] },
  ])("rejects invalid or server-owned fields %j", (data) => {
    expect(accepts(data)).toBe(false);
  });

  it("enforces the explicit snapshot list inclusive bound", () => {
    expect(accepts({ items: [] })).toBe(true);
    expect(accepts({ items: Array(10_000).fill({ input: "ok" }) })).toBe(true);
    expect(accepts({ items: Array(10_001).fill({ input: "ok" }) })).toBe(false);
  });

  it.each(invalidOperations)("rejects malformed operation %j", (operation) => {
    expect(accepts({ base_version_id: null, operations: [operation] })).toBe(
      false,
    );
  });

  it.each(preservedOperations)("accepts a typed operation %j", (operation) => {
    expect(accepts({ base_version_id: null, operations: [operation] })).toBe(
      true,
    );
  });

  it("enforces the operations list inclusive bound", () => {
    const operation = { op: "update_cell", value: { nested: [null, 42] } };
    expect(
      accepts({
        base_version_id: null,
        operations: Array(10_000).fill(operation),
      }),
    ).toBe(true);
    expect(
      accepts({
        base_version_id: null,
        operations: Array(10_001).fill(operation),
      }),
    ).toBe(false);
  });
});

// Union post-processing must retain fields, not merely accept then strip them.
it.each([
  {
    items: [
      {
        input: { nested: ["text", 42, false, null] },
        expected: ["answer", null],
        metadata: { nullable: null, score: 1 },
        example_id: null,
        external_id: null,
        source_trace_id: null,
        source_span_id: null,
        legacy_row_id: null,
      },
    ],
    parent_version_id: null,
    metadata: { tags: ["eval", null] },
    source_revision: "",
  },
  { base_version_id: null, operations: [], description: "", tag: "baseline" },
  {
    base_version_id: null,
    restore_from: { version: 1, nested: [null, false] },
  },
  {
    base_version_id: null,
    operations: [{ op: "update_cell", value: { nested: [null, false, 42] } }],
  },
  { items: [{ input: false }] },
])("preserves every declared field in the generated union %j", (data) => {
  expect(DatasetVersionsCreateBody.parse(data)).toEqual(data);
});

it.each(preservedOperations)(
  "preserves the typed operation fields %j",
  (operation) => {
    const data = { base_version_id: null, operations: [operation] };
    expect(DatasetVersionsCreateBody.parse(data)).toEqual(data);
  },
);
