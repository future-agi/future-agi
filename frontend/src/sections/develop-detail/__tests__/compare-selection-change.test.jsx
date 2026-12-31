/* eslint-disable react/prop-types */
// The compare Summary while the selection changes: each figure stands under
// the name of its own dataset. compare-stats answers {dataset id: figures}
// (pinned by test_dataset_compare_api.py); names and ids are paired by
// position, and the dataset list has an order of its own.
import React, { useState } from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: mocks.get, post: mocks.post },
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));

import CompareDatasetDrawer from "../CompareDatasetDrawer";
import CompareDatasetsTop from "../CompareDatasetsTop";
import CompareSummaryTab from "../DatasetSummaryTab/CompareSummaryTab";

const NAMES = ["First", "Second", "Third", "Fourth"];
const TIMES = { d1: 1000, d2: 2000, d3: 3000, d4: 4000 };
// Newest first, unlike the selection.
const OPTIONS = NAMES.map((label, i) => ({
  label,
  value: `d${i + 1}`,
})).reverse();
const promptStats = (id) => ({
  avg_tokens: 30,
  avg_cost: 0.000045,
  avg_time: TIMES[id],
  prompts: [
    {
      id: `rp-${id}`,
      name: "Answer",
      input_token: 10,
      output_token: 20,
      total_token: 30,
    },
  ],
});

function Compare() {
  const [ids, setIds] = useState(["d1", "d2", "d3", "d4"]);
  const [names, setNames] = useState(NAMES);
  const [baseColumn, setBaseColumn] = useState("input");
  const noop = () => {};
  return (
    <>
      <CompareDatasetsTop
        datasetOptions={OPTIONS}
        selectedDatasetData={names}
        setSelectedDatasetData={setNames}
        setSelectedDatasetsValuesInParent={setIds}
        setBaseColumn={setBaseColumn}
        setIsCompareDataset={noop}
        setIsChooseWinnerSelected={noop}
        setCurrentTab={noop}
        setCompareFromOutSide={noop}
        setIsChooseWinnerButtonVisible={noop}
        setIsCommonColumn={noop}
      />
      <button type="button" onClick={() => setBaseColumn("question")}>
        Other base column
      </button>
      <CompareSummaryTab
        selectedDatasetData={names}
        selectedDatasets={ids}
        setIsChooseWinnerButtonVisible={noop}
        isCommonColumn
        commonColumn={[]}
        baseColumn={baseColumn}
      />
    </>
  );
}

const mount = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={["/datasets/d1"]}>
          <Routes>
            <Route path="/datasets/:dataset" element={ui} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
const lineOf = async (figure) =>
  (await screen.findByText(figure)).parentElement;
const promptReads = () =>
  mocks.post.mock.calls
    .map(([, body]) => body)
    .filter((body) => body.stat_type === "run_prompt");

beforeEach(() => {
  mocks.post.mockReset();
  mocks.post.mockImplementation(async (url, body) => {
    const first = url.match(/datasets\/([^/]+)\/compare-stats/)[1];
    const read = body.stat_type === "run_prompt" ? promptStats : () => [];
    const result = Object.fromEntries(
      [first, ...body.dataset_ids].map((id) => [id, read(id)]),
    );
    return { data: { status: true, result } };
  });
});
afterEach(cleanup);

describe("compare Summary while the selection changes", () => {
  it("reads the new selection and keeps each figure under its dataset", async () => {
    mount(<Compare />);
    fireEvent.click(screen.getByRole("tab", { name: "Prompt" }));
    expect(await lineOf("2000ms")).toHaveTextContent("Second");
    expect(screen.getAllByText("$0.000045")).toHaveLength(4);

    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove Second from the comparison",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByText("2000ms")).not.toBeInTheDocument(),
    );
    expect(await lineOf("1000ms")).toHaveTextContent("First");
    expect(await lineOf("3000ms")).toHaveTextContent("Third");
    expect(await lineOf("4000ms")).toHaveTextContent("Fourth");
    expect(promptReads().map((body) => body.dataset_ids)).toEqual([
      ["d2", "d3", "d4"],
      ["d3", "d4"],
    ]);
  });

  it("reads again for another base column", async () => {
    mount(<Compare />);
    fireEvent.click(screen.getByRole("tab", { name: "Prompt" }));
    await lineOf("1000ms");
    fireEvent.click(screen.getByRole("button", { name: "Other base column" }));
    await waitFor(() =>
      expect(promptReads().map((body) => body.base_column_name)).toEqual([
        "input",
        "question",
      ]),
    );
  });

  it("keeps the picked dataset's name and leaves a removed one", async () => {
    mount(<Compare />);
    fireEvent.click(screen.getByRole("tab", { name: "Prompt" }));
    await lineOf("3000ms");
    fireEvent.click(screen.getByRole("button", { name: /Third$/ }));
    expect(await lineOf("3000ms")).toHaveTextContent("Third");
    expect(screen.queryByText("1000ms")).not.toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove Second from the comparison",
      }),
    );
    await waitFor(() => expect(promptReads()).toHaveLength(2));
    expect(await lineOf("3000ms")).toHaveTextContent("Third");

    fireEvent.click(
      screen.getByRole("button", { name: "Remove Third from the comparison" }),
    );
    expect(await lineOf("1000ms")).toHaveTextContent("First");
    expect(await lineOf("4000ms")).toHaveTextContent("Fourth");
  });
});

describe("compare selection", () => {
  it("opens the drawer again with the ids in the order of the names", () => {
    const onSelectedDatasetsChange = vi.fn();
    mount(
      <CompareDatasetDrawer
        compareDatasetDrawerVisible
        onCompareDatasetDrawerClose={vi.fn()}
        datasetOptions={OPTIONS}
        alreadySelectedDatasets={["First", "Second", "Third"]}
        setBaseColumnDrawerVisible={vi.fn()}
        onSelectedDatasetsChange={onSelectedDatasetsChange}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
    expect(onSelectedDatasetsChange).toHaveBeenCalledWith(
      ["d1", "d2", "d3"],
      ["First", "Second", "Third"],
    );
  });

  it("keeps the base column when the hidden datasets are opened", () => {
    const names = Array.from({ length: 7 }, (_, i) => `Dataset ${i + 1}`);
    const setBaseColumn = vi.fn();
    mount(
      <CompareDatasetsTop
        datasetOptions={names.map((label, i) => ({
          label,
          value: `d${i + 1}`,
        }))}
        selectedDatasetData={names}
        setBaseColumn={setBaseColumn}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "+1 more" }));
    expect(
      screen.getByRole("dialog", { name: "Compare datasets" }),
    ).toBeInTheDocument();
    expect(setBaseColumn).not.toHaveBeenCalled();
  });
});
