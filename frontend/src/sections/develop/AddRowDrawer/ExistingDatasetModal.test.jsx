import { describe, expect, it } from "vitest";
import {
  getExistingDatasetConfigValues,
  mergeTargetDatasetColumns,
} from "./existingDatasetMapping";
import { getAddRowsFromExistingPayload } from "./existingDatasetPayload";
import { getCreatedDatasetCopyId } from "./existingDatasetResponse";
import { existingDatasetValidationSchema } from "./validation";

describe("existingDatasetValidationSchema num_rows", () => {
  const schema = existingDatasetValidationSchema("target-dataset", {
    "Column 1": true,
  });
  const formValues = {
    name: "",
    value: "source-dataset",
    dataType: "importData",
    config: { mapping: { "Column 1": "target-1" } },
  };

  it.each(["", undefined, 1, 5])("accepts a row count of %s", (numRows) => {
    const result = schema.safeParse({ ...formValues, num_rows: numRows });

    expect(result.success).toBe(true);
  });

  it.each([0, -1, 2.5, NaN])("rejects a row count of %s", (numRows) => {
    const result = schema.safeParse({ ...formValues, num_rows: numRows });

    expect(result.success).toBe(false);
    expect(result.error.issues.map((issue) => issue.path)).toEqual([
      ["num_rows"],
    ]);
  });
});

describe("getAddRowsFromExistingPayload", () => {
  const columnMapping = { "source-1": "target-1" };

  it("sends the row count when one is entered", () => {
    expect(
      getAddRowsFromExistingPayload({
        sourceDatasetId: "source-dataset",
        columnMapping,
        numRows: 5,
      }),
    ).toEqual({
      source_dataset_id: "source-dataset",
      column_mapping: columnMapping,
      num_rows: 5,
    });
  });

  it.each(["", undefined, null])(
    "leaves num_rows out when the row count is %s",
    (numRows) => {
      expect(
        getAddRowsFromExistingPayload({
          sourceDatasetId: "source-dataset",
          columnMapping,
          numRows,
        }),
      ).toEqual({
        source_dataset_id: "source-dataset",
        column_mapping: columnMapping,
      });
    },
  );
});

describe("getCreatedDatasetCopyId", () => {
  it("reads the canonical snake_case add-as-new response id", () => {
    expect(
      getCreatedDatasetCopyId({
        data: {
          result: {
            dataset_id: "dataset-copy",
          },
        },
      }),
    ).toBe("dataset-copy");
  });

  it("keeps clone/duplicate id fallbacks for legacy callers", () => {
    expect(
      getCreatedDatasetCopyId({
        data: {
          result: {
            new_dataset_id: "dataset-clone",
          },
        },
      }),
    ).toBe("dataset-clone");
  });
});

describe("getExistingDatasetConfigValues", () => {
  const sourceColumns = [
    { id: "source-1", name: "Column 1" },
    { id: "source-2", name: "Column 2" },
    { id: "source-3", name: "Source only" },
  ];

  it("defaults add-as-new mappings to source column names", () => {
    expect(getExistingDatasetConfigValues(sourceColumns)).toEqual({
      mapping: {
        "Column 1": "Column 1",
        "Column 2": "Column 2",
        "Source only": "Source only",
      },
    });
  });

  it("prefills same-name target column ids for existing dataset imports", () => {
    expect(
      getExistingDatasetConfigValues(sourceColumns, {
        isAddingToExistingDataset: true,
        targetColumns: [
          { id: "target-1", name: "Column 1" },
          { id: "target-2", name: "Column 2" },
        ],
      }),
    ).toEqual({
      mapping: {
        "Column 1": "target-1",
        "Column 2": "target-2",
        "Source only": "",
      },
    });
  });

  it("remaps to updated target column names after a column rename", () => {
    expect(
      getExistingDatasetConfigValues(
        [{ id: "source-1", name: "Renamed Column" }],
        {
          isAddingToExistingDataset: true,
          targetColumns: [{ id: "target-1", name: "Renamed Column" }],
        },
      ),
    ).toEqual({
      mapping: {
        "Renamed Column": "target-1",
      },
    });
  });

  it("preserves skipValue and valid target ids on refetch, and re-matches invalid target ids", () => {
    expect(
      getExistingDatasetConfigValues(sourceColumns, {
        isAddingToExistingDataset: true,
        targetColumns: [
          { id: "target-1", name: "Column 1" },
          { id: "target-2", name: "Column 2" },
          { id: "target-alt", name: "Other" },
        ],
        existingMapping: {
          "Column 1": "__skip__",
          "Column 2": "target-alt",
          "Source only": "deleted-target-id",
        },
        skipValue: "__skip__",
      }),
    ).toEqual({
      mapping: {
        "Column 1": "__skip__",
        "Column 2": "target-alt",
        "Source only": "",
      },
    });

    expect(
      getExistingDatasetConfigValues(
        [{ id: "source-1", name: "Column 1" }],
        {
          isAddingToExistingDataset: true,
          targetColumns: [{ id: "target-1", name: "Column 1" }],
          existingMapping: { "Column 1": "deleted-target-id" },
          skipValue: "__skip__",
        },
      ),
    ).toEqual({
      mapping: {
        "Column 1": "target-1",
      },
    });
  });
});

describe("mergeTargetDatasetColumns", () => {
  it("prefers freshly fetched renamed columns over stale locally created entries", () => {
    const merged = mergeTargetDatasetColumns(
      [
        { id: "col-1", name: "Renamed Column" },
        { id: "col-2", name: "Existing Column" },
      ],
      [
        { id: "col-1", name: "Old Column Name" },
        { id: "col-3", name: "Newly Created Column" },
      ],
    );

    expect(merged).toEqual([
      { id: "col-1", name: "Renamed Column" },
      { id: "col-2", name: "Existing Column" },
      { id: "col-3", name: "Newly Created Column" },
    ]);
  });
});
