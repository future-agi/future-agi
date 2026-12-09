/* eslint-disable react/prop-types */
// Brand-new dataset with zero rows in the New experiment drawer: show the row
// requirement and a Go to Data tab action that goes through requestClose
// (asking before discarding a draft and replacing the URL so new_experiment=1
// is not left in history), and hide the requirement once rows load.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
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

const theme = createTheme({ palette: palette("light") });

const HistoryProbe = () => {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="location">{`${pathname}${search}`}</output>
      <button
        type="button"
        data-testid="history-back"
        onClick={() => navigate(-1)}
      >
        Back
      </button>
    </>
  );
};

let client;
let tableResponse;

function openDrawer() {
  useRunExperimentStore.getState().initiateCreateMode({});
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={[
            "/dashboard/develop",
            `/dashboard/develop/${DATASET_ID}?tab=experiments&new_experiment=1`,
          ]}
          initialIndex={1}
        >
          <Routes>
            <Route path="/dashboard/develop" element={<HistoryProbe />} />
            <Route
              path="/dashboard/develop/:dataset"
              element={
                <>
                  <RunExperiment />
                  <HistoryProbe />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  useRunExperimentStore.getState().reset();
  usePickerUi.setState({ level: 0, hold: null, layers: 0, deepEntry: null });
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });
  tableResponse = {
    data: {
      status: true,
      result: {
        column_config: [],
        table: [],
        metadata: { total_rows: 0, dataset_name: "fresh-dataset" },
      },
    },
  };
  axiosGetMock.mockReset();
  axiosGetMock.mockImplementation(async (url) => {
    if (url === endpoints.develop.getDatasetDetail(DATASET_ID))
      return tableResponse;
    if (url === `/model-hub/experiments/v2/suggest-name/${DATASET_ID}/`)
      return { data: suggestNameResponse };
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
  usePickerUi.setState({ level: 0, hold: null, layers: 0, deepEntry: null });
  setLaunchOverrideForTest(null);
});

describe("New experiment drawer on a dataset with zero rows", () => {
  it("shows the row requirement and replaces the URL with the Data tab when there is no draft", async () => {
    openDrawer();

    const banner = await screen.findByTestId("no-rows-requirement");
    expect(banner).toHaveTextContent(
      "This dataset has no rows yet. Add at least one row on the Data tab before running an experiment.",
    );

    const goButton = within(banner).getByTestId("no-rows-go-to-data");
    expect(goButton).toHaveTextContent("Go to Data tab");
    fireEvent.click(goButton);

    expect(
      screen.queryByRole("dialog", { name: "Discard this draft?" }),
    ).toBeNull();
    expect(useRunExperimentStore.getState().openRunExperiment).toBe(false);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/develop/${DATASET_ID}?tab=data`,
    );

    // replace: true keeps new_experiment=1 out of browser history.
    fireEvent.click(screen.getByTestId("history-back"));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/develop",
    );
  });

  it("hides the zero-row requirement once rows load for the dataset", async () => {
    openDrawer();

    // First verify this drawer actually renders the notice at zero rows.
    expect(await screen.findByTestId("no-rows-requirement")).toBeVisible();

    // Once rows exist and the sample query refetches, the notice must disappear.
    tableResponse = {
      data: {
        status: true,
        result: {
          column_config: [
            {
              id: "col-q",
              name: "question",
              origin_type: "others",
              data_type: "text",
              stats: { total: 2, empty_count: 0 },
            },
          ],
          table: [
            { row_id: "row-1", "col-q": { cell_value: "Hello" } },
            { row_id: "row-2", "col-q": { cell_value: "World" } },
          ],
          metadata: { total_rows: 2, dataset_name: "fresh-dataset" },
        },
      },
    };
    await act(async () => {
      await client.invalidateQueries({
        queryKey: ["experiment-create", "sample-table"],
      });
    });

    await screen.findByText("2 rows");
    await waitFor(() =>
      expect(screen.queryByTestId("no-rows-requirement")).toBeNull(),
    );
    expect(screen.queryByTestId("no-rows-go-to-data")).toBeNull();
  });

  it("asks to discard a draft before leaving via Go to Data tab and does not leave new_experiment in history", async () => {
    openDrawer();

    await screen.findByTestId("no-rows-requirement");
    const nameInput = screen.getByRole("textbox", {
      name: /^Experiment name/,
    });
    fireEvent.change(nameInput, { target: { value: "Draft prompt run" } });

    fireEvent.click(screen.getByTestId("no-rows-go-to-data"));

    const confirm = await screen.findByRole("dialog", {
      name: "Discard this draft?",
    });
    expect(useRunExperimentStore.getState().openRunExperiment).toBe(true);
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/develop/${DATASET_ID}?tab=experiments&new_experiment=1`,
    );

    // Keep editing preserves the draft and stays in the drawer.
    fireEvent.click(within(confirm).getByRole("button", { name: "Keep editing" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Discard this draft?" }),
      ).toBeNull(),
    );
    expect(useRunExperimentStore.getState().openRunExperiment).toBe(true);
    expect(nameInput).toHaveValue("Draft prompt run");
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/develop/${DATASET_ID}?tab=experiments&new_experiment=1`,
    );

    // Confirming discard closes the drawer and replaces the URL with ?tab=data.
    fireEvent.click(screen.getByTestId("no-rows-go-to-data"));
    const confirmAgain = await screen.findByRole("dialog", {
      name: "Discard this draft?",
    });
    fireEvent.click(
      within(confirmAgain).getByRole("button", { name: "Discard changes" }),
    );

    await waitFor(() =>
      expect(useRunExperimentStore.getState().openRunExperiment).toBe(false),
    );
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/develop/${DATASET_ID}?tab=data`,
    );

    fireEvent.click(screen.getByTestId("history-back"));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/develop",
    );
  });
});
