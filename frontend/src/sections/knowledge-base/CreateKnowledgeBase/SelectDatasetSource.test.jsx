import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import SelectDatasetSource from "./SelectDatasetSource";

const mockDatasets = [
  { id: "ds-1", name: "Support tickets" },
  { id: "ds-2", name: "FAQ dataset" },
];
// Only ever returned when the query is actually re-run with this search term
// — it's not in mockDatasets, so it can never appear via the existing
// client-side label filter alone. Its appearance is the only way to prove
// onSearchChange reached useDatasetsList's `search` param, not just the
// dropdown's own local filtering of the initial page.
const searchOnlyDataset = { id: "ds-3", name: "Archived export Q1" };
const mockColumns = [
  { id: "col-1", name: "question" },
  { id: "col-2", name: "answer" },
];

vi.mock("@tanstack/react-query", async () => {
  const actual = await vi.importActual("@tanstack/react-query");
  return {
    ...actual,
    useQuery: ({ queryKey, enabled }) => {
      if (queryKey[0] === "datasets") {
        const search = queryKey[4];
        if (search === "slow") return { data: undefined, isLoading: true };
        const items = search === "archive" ? [searchOnlyDataset] : mockDatasets;
        return {
          data: { items, total: items.length },
          isLoading: false,
        };
      }
      if (queryKey[0] === "kb-dataset-columns") {
        return {
          data: enabled ? mockColumns : undefined,
          isLoading: false,
        };
      }
      return { data: undefined, isLoading: false };
    },
  };
});

describe("SelectDatasetSource", () => {
  it("disables the column picker until a dataset is chosen, and resets columns on dataset change", async () => {
    const user = userEvent.setup();
    const setDataset = vi.fn();
    const setColumnIds = vi.fn();

    render(
      <SelectDatasetSource
        dataset={null}
        setDataset={setDataset}
        columnIds={[]}
        setColumnIds={setColumnIds}
      />,
    );

    expect(
      screen.getByPlaceholderText("Select a dataset first"),
    ).toBeDisabled();

    await user.click(screen.getByPlaceholderText("Select dataset"));
    await user.click(await screen.findByText("Support tickets"));

    expect(setDataset).toHaveBeenCalledWith({
      label: "Support tickets",
      value: "ds-1",
    });
    expect(setColumnIds).toHaveBeenCalledWith([]);
  });

  it("passes the full selected array back through setColumnIds on multi-select", async () => {
    const user = userEvent.setup();
    const setColumnIds = vi.fn();

    render(
      <SelectDatasetSource
        dataset={{ label: "Support tickets", value: "ds-1" }}
        setDataset={vi.fn()}
        columnIds={[]}
        setColumnIds={setColumnIds}
      />,
    );

    await user.click(screen.getByPlaceholderText("Select columns"));
    await user.click(await screen.findByText("question"));

    expect(setColumnIds).toHaveBeenCalledWith(["col-1"]);
  });

  it("drives the dataset list query from what the user types, not just a fixed page", async () => {
    const user = userEvent.setup();

    render(
      <SelectDatasetSource
        dataset={null}
        setDataset={vi.fn()}
        columnIds={[]}
        setColumnIds={vi.fn()}
      />,
    );

    const datasetField = screen.getByPlaceholderText("Select dataset");
    await user.click(datasetField);
    expect(await screen.findByText("Support tickets")).toBeInTheDocument();

    await user.type(datasetField, "archive");

    await waitFor(() => {
      expect(screen.getByText("Archived export Q1")).toBeInTheDocument();
    });
  });

  it("stays usable while a search is loading", async () => {
    const user = userEvent.setup();

    render(
      <SelectDatasetSource
        dataset={null}
        setDataset={vi.fn()}
        columnIds={[]}
        setColumnIds={vi.fn()}
      />,
    );

    const datasetField = screen.getByPlaceholderText("Select dataset");
    await user.click(datasetField);
    await user.type(datasetField, "slow");

    expect(await screen.findByText("Loading datasets...")).toBeInTheDocument();
    expect(datasetField).toBeEnabled();
  });

  it("shows the name of a chosen dataset that is not in the current results", () => {
    render(
      <SelectDatasetSource
        dataset={{ label: searchOnlyDataset.name, value: searchOnlyDataset.id }}
        setDataset={vi.fn()}
        columnIds={[]}
        setColumnIds={vi.fn()}
      />,
    );

    expect(screen.getByPlaceholderText("Select dataset")).toHaveValue(
      searchOnlyDataset.name,
    );
  });
});
