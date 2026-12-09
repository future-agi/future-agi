/* eslint-disable react/prop-types */
// New experiment drawer, step 1: Continue stays unavailable (with its reason
// next to it) while no run is added, and the drawer warns in plain words
// when every chosen row is empty. The real drawer, form and footer render;
// only network and unrelated widgets are stubbed.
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

const ROWS = 20;
let client;
let table;

const column = (id, name, empty) => ({
  id,
  name,
  origin_type: "others",
  data_type: "text",
  stats: { total: ROWS, empty_count: empty },
});
const rowsOf = (cols, filled) =>
  Array.from({ length: ROWS }, (_, i) => ({
    row_id: `row-${i}`,
    ...Object.fromEntries(
      cols.map((c) => [c.id, { cell_value: filled ? `value ${i}` : null }]),
    ),
  }));
const tableOf = (cols, filled) => ({
  data: {
    status: true,
    result: {
      column_config: cols,
      table: rowsOf(cols, filled),
      metadata: { total_rows: ROWS, dataset_name: "support-qa" },
    },
  },
});

function openDrawer() {
  useRunExperimentStore.getState().initiateCreateMode({});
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
  const cols = [
    column("col-q", "question", ROWS),
    column("col-a", "expected_answer", ROWS),
  ];
  table = tableOf(cols, false);
  axiosGetMock.mockReset();
  axiosGetMock.mockImplementation(async (url) => {
    if (url === endpoints.develop.getDatasetDetail(DATASET_ID)) return table;
    if (url === `/model-hub/experiments/v2/suggest-name/${DATASET_ID}/`)
      return { data: suggestNameResponse };
    // The version list must carry `versions` (an empty list), or the
    // wizard's version query keeps throwing in its select.
    if (url === endpoints.develop.versions.list(DATASET_ID))
      return { data: { status: true, result: { versions: [] } } };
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

describe("new experiment drawer before the first run", () => {
  it("keeps Continue unavailable while no run is added and says why next to it", async () => {
    openDrawer();
    await screen.findByText("· none yet");
    const button = screen.getByTestId("wizard-continue");
    await waitFor(() => expect(button).toBeDisabled());
    const reason = screen.getByTestId("continue-needs-run");
    expect(reason).toBeVisible();
    expect(reason).toHaveTextContent("Add a way to run above to continue.");
    expect(button).toHaveAccessibleDescription(
      "Add a way to run above to continue.",
    );
  });
});

describe("new experiment drawer over empty rows", () => {
  it("warns in plain words when every chosen row is empty", async () => {
    openDrawer();
    const warning = await screen.findByTestId("empty-rows-warning");
    expect(warning).toHaveTextContent(
      "All 20 chosen rows are empty, so every run would get blank input. Fill in the rows on the Data tab first.",
    );
  });

  it("says nothing about empty rows when some rows have values", async () => {
    table = tableOf(
      [column("col-q", "question", 0), column("col-a", "expected_answer", 0)],
      true,
    );
    openDrawer();
    await screen.findByText("· none yet");
    await waitFor(() =>
      expect(axiosGetMock).toHaveBeenCalledWith(
        endpoints.develop.getDatasetDetail(DATASET_ID),
        expect.anything(),
      ),
    );
    await screen.findByText("20 rows");
    expect(screen.queryByTestId("empty-rows-warning")).toBeNull();
  });
});
