/* eslint-disable react/prop-types */
// OME-900: on Run experiment, a dataset versions reply without result.versions
// must render once, say plainly that earlier versions could not be loaded
// (the existing copy, with Retry), and never loop.
// Module mocks follow int12-new-experiment-continue.test.jsx and
// RunExperiment.datasetVersionPicker.test.jsx.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import { EXPERIMENT_STEP } from "../constants";
import {
  DATASET_ID,
  suggestNameResponse,
} from "src/sections/experiment-detail/__tests__/experiment-snake-case.fixtures";

const axiosGetMock = vi.hoisted(() => vi.fn());
const formRenders = vi.hoisted(() => ({ count: 0 }));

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
vi.mock("src/api/experiment/use-experiment-derived-variables", () => ({
  useExperimentDerivedVariables: () => ({ data: {} }),
}));
vi.mock("src/api/experiment/use-get-exp-jsonschema", () => ({
  useGetExperimentJSONSchema: () => ({ data: {} }),
}));
vi.mock("src/hooks/useGetExperimentDetails", () => ({
  useGetExperimentDetails: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/hooks/use-debounce", () => ({
  useDebounce: (value) => value,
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
vi.mock(
  "src/sections/develop-detail/DataTab/Versions/useUnsavedSelection",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUnsavedSelection: () => ({ sentence: null }),
  }),
);
vi.mock("../StepperForExperiment", () => ({
  default: () => {
    formRenders.count += 1;
    return null;
  },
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
vi.mock("../VariableMappingTable", () => ({ default: () => null }));
vi.mock("../StepperComponentExperiment/ReadsOnSampleTable", () => ({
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

const VERSIONS_URL = endpoints.develop.versions.list(DATASET_ID);
const CURRENT_ROWS_HELPER =
  "The rows are copied when the experiment is created. Later edits to the dataset don't change its inputs.";

const currentTable = {
  data: {
    status: true,
    result: {
      column_config: [
        {
          id: "question-column",
          name: "question",
          origin_type: "others",
          data_type: "text",
          role: "input",
        },
      ],
      table: [
        {
          row_id: "row-1",
          order: 0,
          "question-column": { cell_value: "Hello" },
        },
      ],
      metadata: { total_rows: 1, dataset_name: "Questions" },
    },
  },
};

const emptyRunsResponse = {
  data: {
    status: true,
    result: {
      count: 0,
      offset: 0,
      has_more: false,
      next: null,
      baseline: null,
      metric_defs: [],
      results: [],
    },
  },
};

let client;
let versionsAnswer;

const versionCalls = () =>
  axiosGetMock.mock.calls.filter(([url]) => url === VERSIONS_URL);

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
  formRenders.count = 0;
  versionsAnswer = async () => ({ data: { status: true, result: {} } });
  useRunExperimentStore.getState().reset();
  usePickerUi.setState({ level: 0, hold: null, layers: 0, deepEntry: null });
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: madeRealSurfaceIds(),
  });
  axiosGetMock.mockReset();
  axiosGetMock.mockImplementation(async (url) => {
    if (url === endpoints.develop.getDatasetDetail(DATASET_ID))
      return currentTable;
    if (url === endpoints.develop.experiment.suggestName(DATASET_ID))
      return { data: suggestNameResponse };
    if (url === endpoints.develop.experiment.validateName)
      return { data: { status: true, result: { is_valid: true } } };
    if (url === VERSIONS_URL) return versionsAnswer();
    if (url === endpoints.develop.splits.list(DATASET_ID))
      return {
        data: { status: true, result: { splits: [], no_split_count: 0 } },
      };
    if (url === endpoints.develop.eval.getEvalsList(DATASET_ID))
      return { data: { status: true, result: { evals: [] } } };
    if (url === endpoints.develop.datasetRuns.list(DATASET_ID))
      return emptyRunsResponse;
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

describe("Run experiment with a dataset versions reply missing result.versions", () => {
  it("renders the Run experiment drawer once and says earlier versions could not be loaded when result.versions is missing", async () => {
    const uncaught = vi.fn();
    const consoleError = vi.spyOn(console, "error");
    window.addEventListener("error", uncaught);
    try {
      openDrawer();

      // Step 1 renders its existing empty state and settles cleanly.
      await screen.findByText("· none yet");
      await screen.findByText("1 rows");
      await waitFor(() => {
        expect(versionCalls()).toHaveLength(1);
        expect(
          axiosGetMock.mock.calls.some(
            ([url]) => url === endpoints.develop.experiment.validateName,
          ),
        ).toBe(true);
        expect(client.isFetching()).toBe(0);
      });
      expect(screen.getByTestId("continue-needs-run")).toHaveTextContent(
        "Add a way to run above to continue.",
      );
      await act(async () => {
        await Promise.resolve();
      });
      const settledRenders = formRenders.count;
      expect(settledRenders).toBeLessThan(25);

      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 60));
      });
      expect(formRenders.count).toBe(settledRenders);

      // Step 2 (Data) keeps the current rows and says plainly that earlier
      // versions could not be loaded, with Retry (existing copy).
      act(() => {
        useRunExperimentStore.getState().setCurrentStep(EXPERIMENT_STEP.DATA);
      });
      const picker = await screen.findByTestId("experiment-version-select");
      const combobox = within(picker).getByRole("combobox");
      expect(combobox.textContent).toBe("Current rows");
      expect(screen.getByText(CURRENT_ROWS_HELPER, { exact: true })).toBeTruthy();
      const earlier = await screen.findByTestId("earlier-versions");
      expect(
        within(earlier).getByText(
          "Couldn't load this dataset's earlier versions. The experiment uses the current rows either way.",
        ),
      ).toBeTruthy();
      expect(within(earlier).getByRole("button", { name: "Retry" })).toBeTruthy();

      await waitFor(() => expect(client.isFetching()).toBe(0));
      await act(async () => {
        await Promise.resolve();
      });
      const dataStepRenders = formRenders.count;
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 60));
      });
      expect(formRenders.count).toBe(dataStepRenders);

      fireEvent.mouseDown(combobox);
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
        "Current rows",
      ]);

      expect(versionCalls()).toHaveLength(1);
      expect(uncaught).toHaveBeenCalledTimes(0);
      const loopErrors = consoleError.mock.calls.filter((args) =>
        args.some((arg) => /Maximum update depth/i.test(String(arg))),
      );
      expect(loopErrors).toEqual([]);
    } finally {
      window.removeEventListener("error", uncaught);
      consoleError.mockRestore();
    }
  });

  it.each([
    ["a null versions field", { status: true, result: { versions: null } }],
    [
      "a non-array string versions field",
      { status: true, result: { versions: "unavailable" } },
    ],
    ["a missing result object", { status: true }],
  ])(
    "says earlier versions could not be loaded, without looping, for %s",
    async (_label, body) => {
      versionsAnswer = async () => ({ data: body });
      const uncaught = vi.fn();
      window.addEventListener("error", uncaught);
      try {
        openDrawer();
        await screen.findByText("· none yet");
        await screen.findByText("1 rows");
        await waitFor(() => {
          expect(versionCalls()).toHaveLength(1);
          expect(
            axiosGetMock.mock.calls.some(
              ([url]) => url === endpoints.develop.experiment.validateName,
            ),
          ).toBe(true);
          expect(client.isFetching()).toBe(0);
        });

        act(() => {
          useRunExperimentStore.getState().setCurrentStep(EXPERIMENT_STEP.DATA);
        });
        const picker = await screen.findByTestId("experiment-version-select");
        const combobox = within(picker).getByRole("combobox");
        expect(combobox.textContent).toBe("Current rows");
        const earlier = await screen.findByTestId("earlier-versions");
        expect(
          within(earlier).getByText(/Couldn't load this dataset's earlier versions/),
        ).toBeTruthy();

        await waitFor(() => expect(client.isFetching()).toBe(0));
        await act(async () => {
          await Promise.resolve();
        });
        const settledRenders = formRenders.count;
        expect(settledRenders).toBeLessThan(25);
        await act(async () => {
          await new Promise((resolve) => setTimeout(resolve, 60));
        });
        expect(formRenders.count).toBe(settledRenders);

        fireEvent.mouseDown(combobox);
        expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual([
          "Current rows",
        ]);
        expect(uncaught).toHaveBeenCalledTimes(0);
      } finally {
        window.removeEventListener("error", uncaught);
      }
    },
  );
});
