import { describe, expect, it } from "vitest";
import {
  DatasetAssignmentPatchBody,
  DatasetAssignmentsCreateBody,
  DatasetClassificationReadResponse,
  DatasetClassificationReplaceBody,
  DatasetClassificationReplaceResponse,
  LeaderboardsCreateBody,
  LeaderboardsCreateResponse,
  LeaderboardsListResponse,
  LeaderboardsReadResponse,
  LeaderboardsUpdateBody,
  LeaderboardsUpdateResponse,
} from "src/generated/api-contracts/api.zod";
import { definitionSchema, unknownFields } from "../strictBody";

const dataset = "11111111-1111-4111-8111-111111111111";
const row = "22222222-2222-4222-8222-222222222222";
const person = "33333333-3333-4333-8333-333333333333";
const board = "44444444-4444-4444-8444-444444444444";
const timestamp = "2026-01-01T00:00:00Z";

// Exercise the generated validators, not a mock or a handwritten replacement.
// Null is a value the backend sends and accepts, including as a default.
describe("generated dataset nullable defaults", () => {
  it.each([{}, { due_at: null }])(
    "preserves an assignment without a due date (%j)",
    (extra) => {
      expect(
        DatasetAssignmentsCreateBody.parse({
          row_ids: [row],
          assignee_id: person,
          ...extra,
        }),
      ).toEqual({
        row_ids: [row],
        assignee_id: person,
        note: "",
        due_at: null,
      });
    },
  );

  it("accepts clearing a due date but still validates non-null dates", () => {
    expect(DatasetAssignmentPatchBody.parse({ due_at: null })).toEqual({
      due_at: null,
    });
    expect(DatasetAssignmentPatchBody.parse({ due_at: timestamp })).toEqual({
      due_at: timestamp,
    });
    expect(
      DatasetAssignmentPatchBody.safeParse({ due_at: "not-a-date" }).success,
    ).toBe(false);
  });

  const setup = { truth_column: row, predicted: "output.label" };
  const savedSetup = { ...setup, positive: null, label_map: {} };

  it("keeps the classification defaults on the whole nullable value", () => {
    expect(DatasetClassificationReplaceBody.parse(setup)).toEqual(savedSetup);
    expect(DatasetClassificationReplaceBody.parse(savedSetup)).toEqual(
      savedSetup,
    );
    expect(
      DatasetClassificationReplaceBody.safeParse({ ...setup, positive: 3 })
        .success,
    ).toBe(false);
  });

  it("reads absent classification setup and nullable saved setup fields", () => {
    const absent = { status: true, result: { setup: null, columns: [] } };
    expect(DatasetClassificationReadResponse.parse(absent)).toEqual(absent);
    const read = {
      status: true,
      result: { setup: savedSetup, columns: [] },
    };
    expect(DatasetClassificationReadResponse.parse(read)).toEqual(read);
    const saved = { status: true, result: { setup: savedSetup } };
    expect(DatasetClassificationReplaceResponse.parse(saved)).toEqual(saved);
  });

  const definition = {
    name: "Quality",
    dataset_ids: [dataset],
    columns: [{ key: "quality", label: null }],
    run_filter: "",
    sort: null,
  };

  it.each([
    ["create", LeaderboardsCreateBody],
    ["update", LeaderboardsUpdateBody],
  ])("preserves nullable leaderboard %s defaults", (_name, schema) => {
    expect(
      schema.parse({
        name: definition.name,
        dataset_ids: definition.dataset_ids,
        columns: [{ key: "quality" }],
      }),
    ).toEqual(definition);
    expect(schema.parse(definition)).toEqual(definition);
    expect(schema.safeParse({ ...definition, sort: {} }).success).toBe(false);
    const sorted = {
      ...definition,
      sort: { column: "quality", dir: "desc" },
    };
    expect(schema.parse(sorted)).toEqual(sorted);
  });

  it.each([
    ["create", LeaderboardsCreateResponse],
    ["read", LeaderboardsReadResponse],
    ["update", LeaderboardsUpdateResponse],
  ])("reads nullable fields in the leaderboard %s response", (_name, schema) => {
    const saved = {
      ...definition,
      id: board,
      created_by: "Reviewer",
      created_at: timestamp,
      updated_at: timestamp,
    };
    expect(schema.shape.result.shape.definition.parse(saved)).toEqual(saved);
  });

  it("reads nullable fields in the leaderboard list", () => {
    const summary = {
      ...definition,
      id: board,
      created_by: "Reviewer",
      created_at: timestamp,
      updated_at: timestamp,
      datasets: [{ id: dataset, name: "Questions" }],
      row_count: 0,
      read_error: null,
      unavailable_dataset_count: 0,
    };
    const response = {
      status: true,
      result: {
        count: 1,
        limit: 100,
        offset: 0,
        next: null,
        results: [summary],
        snapshot: "a".repeat(64),
      },
    };
    expect(LeaderboardsListResponse.parse(response)).toEqual(response);
  });
});

describe("experiment recording contract parity", () => {
  it.each(["ExperimentCreateV2", "ExperimentUpdateV2"])(
    "%s declares the recording choice and source",
    (name) => {
      expect(
        unknownFields({ record: false, start_from_experiment_id: null }, name),
      ).toEqual([]);
    },
  );

  it.each([
    "ExperimentCreateV2",
    "ExperimentUpdateV2",
    "ExperimentDetailV2",
  ])("%s types the recording choice and nullable source", (name) => {
    const fields = definitionSchema(name)?.properties;
    expect([
      fields?.record?.type,
      fields?.start_from_experiment_id?.type,
      fields?.start_from_experiment_id?.format,
      fields?.start_from_experiment_id?.["x-nullable"],
    ]).toEqual(["boolean", "string", "uuid", true]);
  });
});
