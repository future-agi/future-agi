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
    {
      id: "col-1",
      name: "customer_query",
      data_type: "text",
      source: "OTHERS",
    },
    {
      id: "col-2",
      name: "expected_intent",
      data_type: "text",
      source: "OTHERS",
    },
    {
      id: "col-prompt",
      name: "prompt_output",
      data_type: "text",
      source: "run_prompt",
    },
    {
      id: "col-eval",
      name: "eval_score",
      data_type: "text",
      source: "evaluation",
    },
    {
      id: "col-exp",
      name: "exp_output",
      data_type: "text",
      source: "experiment",
    },
  ],
  // Real legacy/dev GetColumnDetailView response shape (no `source` field).
  "ds-legacy": [
    { id: "col-1", name: "customer_query", data_type: "text" },
    { id: "col-2", name: "expected_intent", data_type: "text" },
  ],
};

const mockUseGetDatasetColumns = vi.fn((datasetId, options) => ({
  data:
    options?.enabled === false || !datasetId
      ? undefined
      : (mockColumnsByDataset[datasetId] ?? []),
  isLoading: false,
}));

vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: mockDatasets }),
  useGetDatasetColumns: (...args) => mockUseGetDatasetColumns(...args),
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

  it("requests for_scenario=true, renders OTHERS + run_prompt columns, excludes eval/experiment, and keeps selectedColumnIds undefined when untouched", async () => {
    const onValues = vi.fn();
    render(<Harness onValues={onValues} />);

    expect(mockUseGetDatasetColumns).toHaveBeenCalledWith(
      "ds-1",
      { enabled: true },
      { for_scenario: true },
    );

    expect(screen.getByText("Columns to import")).toBeTruthy();
    expect(screen.getByLabelText("customer_query")).toBeTruthy();
    expect(screen.getByLabelText("expected_intent")).toBeTruthy();
    expect(screen.getByLabelText("prompt_output")).toBeTruthy();
    expect(screen.queryByLabelText("eval_score")).toBeNull();
    expect(screen.queryByLabelText("exp_output")).toBeNull();

    expect(screen.getByLabelText("customer_query").checked).toBe(true);
    expect(screen.getByLabelText("expected_intent").checked).toBe(true);
    expect(screen.getByLabelText("prompt_output").checked).toBe(true);
    expect(screen.getByText("(3 of 3 selected)")).toBeTruthy();

    // Untouched default leaves selectedColumnIds undefined so CreateScenarioView
    // omits selected_column_ids and preserves all eligible columns server-side.
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(undefined);
    });
  });

  it("sets selectedColumnIds only when user deselects a column and resets to undefined on Select all", async () => {
    const onValues = vi.fn();
    render(<Harness onValues={onValues} />);

    fireEvent.click(screen.getByLabelText("expected_intent"));
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(["col-1", "col-prompt"]);
    });
    expect(screen.getByText("(2 of 3 selected)")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Select all" }));
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(undefined);
    });
    expect(screen.getByText("(3 of 3 selected)")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Clear all" }));
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith([]);
    });
    expect(screen.getByText("Select at least one column")).toBeTruthy();
  });

  it("falls back to omitting selectedColumnIds when API response lacks source field", async () => {
    const onValues = vi.fn();
    render(<Harness defaultDatasetId="ds-legacy" onValues={onValues} />);

    expect(screen.getByLabelText("customer_query").checked).toBe(true);
    expect(screen.getByLabelText("expected_intent").checked).toBe(true);
    await waitFor(() => {
      expect(onValues).toHaveBeenLastCalledWith(undefined);
    });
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
