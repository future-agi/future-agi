/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { useForm } from "react-hook-form";
import ImportDatasetOption from "../ImportDatasetOption";
import {
  CreateScenarioDefaultValues,
  CreateScenarioType,
  CreateScenarioValidationSchema,
} from "../common";

const mockDatasets = [
  { datasetId: "ds-1", name: "Support Queries", rowCount: 25 },
];

const mockColumnsByDataset = {
  "ds-1": [
    { id: "col-1", name: "customer_query", source: "others" },
    { id: "col-2", name: "expected_intent", source: "others" },
    { id: "col-eval", name: "eval_score", source: "evaluation" },
    { id: "col-exp", name: "exp_output", source: "experiment" },
  ],
};

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: mockDatasets }),
  useGetDatasetColumns: (datasetId, options) => ({
    data:
      options?.enabled === false || !datasetId
        ? undefined
        : (mockColumnsByDataset[datasetId] ?? []),
    isLoading: false,
  }),
}));

vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: ({ label }) => (
    <div data-testid="dataset-select">{label}</div>
  ),
}));

function Harness({ defaultDatasetId = "ds-1", onValues }) {
  const { control, watch } = useForm({
    defaultValues: {
      config: {
        datasetId: defaultDatasetId,
        selectedColumnIds: undefined,
      },
    },
  });
  const selectedColumnIds = watch("config.selectedColumnIds");
  React.useEffect(() => {
    onValues?.(selectedColumnIds);
  }, [selectedColumnIds, onValues]);

  return <ImportDatasetOption control={control} />;
}

describe("ImportDatasetOption column selection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders eligible dataset columns, excludes evaluation/experiment columns, and defaults all to checked", async () => {
    const onValues = vi.fn();
    render(<Harness onValues={onValues} />);

    expect(screen.getByText("Columns to import")).toBeTruthy();
    expect(screen.getByLabelText("customer_query")).toBeTruthy();
    expect(screen.getByLabelText("expected_intent")).toBeTruthy();
    expect(screen.queryByLabelText("eval_score")).toBeNull();
    expect(screen.queryByLabelText("exp_output")).toBeNull();

    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(["col-1", "col-2"]);
    });
    expect(screen.getByLabelText("customer_query").checked).toBe(true);
    expect(screen.getByLabelText("expected_intent").checked).toBe(true);
  });

  it("lets users uncheck specific columns and toggle Clear all / Select all", async () => {
    const onValues = vi.fn();
    render(<Harness onValues={onValues} />);

    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(["col-1", "col-2"]);
    });

    fireEvent.click(screen.getByLabelText("expected_intent"));
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(["col-1"]);
    });
    expect(screen.getByText("(1 of 2 selected)")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Select all" }));
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(["col-1", "col-2"]);
    });

    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith([]);
    });
    expect(screen.getByText("Select at least one column")).toBeTruthy();
  });

  it("hides column picker when no dataset is selected", () => {
    render(<Harness defaultDatasetId="" />);
    expect(screen.queryByText("Columns to import")).toBeNull();
  });
});

describe("CreateScenarioValidationSchema dataset selectedColumnIds", () => {
  const getColumnErrors = (selectedColumnIds) => {
    const result = CreateScenarioValidationSchema.safeParse({
      ...CreateScenarioDefaultValues,
      kind: CreateScenarioType.DATASET,
      config: {
        datasetId: "ds-1",
        ...(selectedColumnIds !== undefined ? { selectedColumnIds } : {}),
      },
    });
    if (result.success) return [];
    return result.error.issues
      .filter((i) => i.path.join(".") === "config.selectedColumnIds")
      .map((i) => i.message);
  };

  it("accepts omitted or non-empty selectedColumnIds and rejects empty array", () => {
    expect(getColumnErrors(undefined)).toEqual([]);
    expect(getColumnErrors(["col-1"])).toEqual([]);
    expect(getColumnErrors([])).toEqual(["Select at least one column"]);
  });
});
