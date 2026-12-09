/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import {
  DATASET_ID,
  suggestNameResponse,
} from "src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures";

const axiosGetMock = vi.hoisted(() => vi.fn());
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  SHOW_UNRELEASED_PARTS: true,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: true }, reason: () => null }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: axiosGetMock,
      post: vi.fn(),
      put: vi.fn(),
    },
  };
});
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [], isLoading: false }),
  useDatasetColumnConfig: () => [],
  useDatasetDerivedVariables: () => ({ data: {} }),
  useGetJsonColumnSchema: () => ({ data: {} }),
  useColumnInfo: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/hooks/useGetExperimentDetails", () => ({
  useGetExperimentDetails: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows", dataset: null, isLoading: false }),
}));
vi.mock("../StepperForExperiment", () => ({ default: () => null }));
vi.mock("../StepperComponentExperiment/DataStep", () => ({
  default: () => null,
}));
vi.mock(
  "../StepperComponentExperiment/EvaluationStepExperimentCreation",
  () => ({ default: () => null }),
);
vi.mock("../StepperComponentExperiment/ReviewStep", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/NewModelRenderWithParamsTool", () => ({
  default: () => null,
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);
vi.mock("../RunTargetPicker", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSources/SourcePicker", () => ({
  default: () => null,
}));
vi.mock("../FirstPromptComposer", () => ({ default: () => null }));
vi.mock("../ToolModesBlock", () => ({ default: () => null }));
vi.mock("../TryOnOneRow", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSettings/RowLimits", () => ({
  default: () => null,
}));
vi.mock("../CostEstimateLine", () => ({ SimpleEstimate: () => null }));
vi.mock("../EstimateDetails", () => ({
  useEstimateDetails: () => ({}),
  EstimateSummary: () => null,
  EstimateBreakdown: () => null,
}));
vi.mock("../RunTray", () => ({ RunTrayDock: () => null }));

import RunExperiment from "../RunExperiment";
import { useRunExperimentStore } from "src/sections/develop-detail/states";
import { usePickerUi } from "src/sections/common/RunSources/pickerUi";

const datasetUrl = endpoints.develop.getDatasetDetail(DATASET_ID);
const columns = [
  {
    id: "question",
    name: "Question",
    origin_type: "others",
    data_type: "text",
    stats: { total: 501, empty_count: 1 },
  },
];
const filledRows = Array.from({ length: 500 }, (_, i) => ({
  row_id: `row-${i + 1}`,
  question: { cell_value: `Value ${i + 1}` },
}));
const tableOf = (table) => ({
  data: {
    status: true,
    result: {
      column_config: columns,
      table,
      metadata: { total_rows: 501, dataset_name: "Example dataset" },
    },
  },
});
let client;
let answerLastPage;

function openDrawer(rowIds) {
  useRunExperimentStore.getState().initiateCreateMode({
    prefill: { row_ids: rowIds, split_ids: ["review-split"] },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/dashboard/develop/${DATASET_ID}`]}>
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={<RunExperiment />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  useRunExperimentStore.getState().reset();
  usePickerUi.setState({ level: 0 });
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });
  answerLastPage = () =>
    tableOf([{ row_id: "row-501", question: { cell_value: null } }]);
  axiosGetMock.mockReset();
  axiosGetMock.mockImplementation(async (url, { params } = {}) => {
    if (url === datasetUrl) {
      if (params.page_size === 50) return tableOf(filledRows.slice(0, 50));
      return params.current_page_index === 0
        ? tableOf(filledRows)
        : answerLastPage();
    }
    if (url === `/model-hub/experiments/v2/suggest-name/${DATASET_ID}/`)
      return { data: suggestNameResponse };
    if (url === endpoints.develop.versions.list(DATASET_ID))
      return { data: { status: true, result: { versions: [] } } };
    if (url === endpoints.develop.splits.list(DATASET_ID))
      return {
        data: {
          status: true,
          result: { splits: [{ id: "review-split", name: "Review" }] },
        },
      };
    if (url === endpoints.develop.runPrompt.promptExecutions())
      return { data: { results: [], current_page: 1, total_pages: 1 } };
    return { data: { status: true, result: {} } };
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  useRunExperimentStore.getState().reset();
  setLaunchOverrideForTest(null);
});

describe("New experiment over explicitly selected rows", () => {
  it("warns when the chosen row is empty on a later page of the chosen split", async () => {
    openDrawer(["row-501"]);
    expect(
      await screen.findByText(
        /The 1 chosen row is empty/,
        {},
        { timeout: 4000 },
      ),
    ).toBeVisible();
    expect(axiosGetMock).toHaveBeenCalledWith(
      datasetUrl,
      expect.objectContaining({
        params: expect.objectContaining({
          current_page_index: 1,
          filters: expect.stringContaining("review-split"),
        }),
      }),
    );
  });

  it.each([
    "filled",
    "missing",
    "unavailable",
    "blank beside a filled selection",
  ])("does not warn when a row on a later page is %s", async (caseName) => {
    const blank = answerLastPage;
    answerLastPage = vi.fn(() => {
      if (caseName === "unavailable") throw new Error("Table read failed");
      if (caseName === "missing") return tableOf([]);
      if (caseName === "filled")
        return tableOf([{ ...filledRows[0], row_id: "row-501" }]);
      return blank();
    });
    openDrawer(
      caseName === "blank beside a filled selection"
        ? ["row-1", "row-501"]
        : ["row-501"],
    );
    await waitFor(() => expect(answerLastPage).toHaveBeenCalled(), {
      timeout: 4000,
    });
    await waitFor(() =>
      expect(
        client.isFetching({
          queryKey: ["experiment-create", "selected-scope-rows"],
        }),
      ).toBe(0),
    );
    expect(screen.queryByTestId("empty-rows-warning")).not.toBeInTheDocument();
  });

  it("uses the first page without another read when it contains the selection", async () => {
    openDrawer(["row-1"]);
    await screen.findByText("1 rows");
    await waitFor(
      () =>
        expect(
          client.getQueryState([
            "experiment-create",
            "sample-table",
            DATASET_ID,
            "latest",
            "review-split",
          ])?.status,
        ).toBe("success"),
      { timeout: 4000 },
    );
    expect(
      axiosGetMock.mock.calls.filter(([url]) => url === datasetUrl),
    ).toHaveLength(1);
    expect(screen.queryByText(/chosen row is empty/)).not.toBeInTheDocument();
  });
});
