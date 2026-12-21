import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import DatasetTestMode from "../DatasetTestMode";

// The Dataset tab applies the mapping saved with the viewed version once the
// chosen dataset's columns are known: before name matching, and only for
// columns that exist in that dataset.
vi.mock("src/utils/axios", async (original) => {
  const actual = await original();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("../useMapToVariable", () => ({
  useMapToVariable: () => ({
    renderRowMapAction: () => null,
    mapMenu: null,
    rowHoverSx: {},
  }),
}));
vi.mock("../../hooks/useCompositeEval", () => ({
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("../EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockImplementation(async (url) => {
    if (url === endpoints.develop.getDatasetDetail("dataset")) {
      return {
        data: {
          result: {
            column_config: [
              { id: "question-column", name: "question", data_type: "text" },
              { id: "reply-column", name: "reply", data_type: "text" },
            ],
            table: [
              {
                "question-column": { cell_id: "q", cell_value: "Is it on?" },
                "reply-column": { cell_id: "r", cell_value: "Yes" },
              },
            ],
            metadata: { total_rows: 1 },
          },
        },
      };
    }
    return {
      data: {
        status: true,
        result: { datasets: [{ id: "dataset", name: "Dataset" }] },
      },
    };
  });
});

const renderDataset = (props) => {
  const ref = React.createRef();
  const onTestMappingChange = vi.fn();
  render(
    <DatasetTestMode
      ref={ref}
      templateId="eval"
      initialDatasetId="dataset"
      model="turing_large"
      variables={["question", "output"]}
      onTestMappingChange={onTestMappingChange}
      {...props}
    />,
  );
  return { ref, onTestMappingChange };
};

describe("Dataset tab with a saved mapping", () => {
  it("maps a variable to its saved column ahead of name matching", async () => {
    const { ref, onTestMappingChange } = renderDataset({
      preferredMapping: { output: "reply" },
    });
    await screen.findByTitle("Is it on?");
    await waitFor(() =>
      expect(ref.current.mapping).toEqual({
        question: "question",
        output: "reply",
      }),
    );
    expect(onTestMappingChange).toHaveBeenLastCalledWith({
      mapping: { question: "question", output: "reply" },
    });
  });

  it("skips a saved column the chosen dataset does not have", async () => {
    const { ref } = renderDataset({
      preferredMapping: { output: "missing_column" },
    });
    await screen.findByTitle("Is it on?");
    await waitFor(() =>
      expect(ref.current.mapping).toEqual({ question: "question" }),
    );
  });
});
