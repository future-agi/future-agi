/* eslint-disable react/prop-types */
// DatasetHeaderBar + NewExperimentButton + LeaderboardShell sharing one
// QueryClient:
// - F1: a finished synthetic dataset opened at ?tab=experiments has an enabled
//   header New experiment button and no processing text.
// - F2: synthetic generation transitions from processing to ready on this tab.
// - F6: DatasetHeaderBar names the zero-row or processing disabledReason only
//   when the dataset's own page-0 read reports it, keeping the default tooltip
//   when page-0 is absent (e.g. a dataset outside the first 100 list items).
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { useDatasetOriginStore } from "src/sections/develop-detail/states";
import { LeaderboardShell } from "src/sections/develop-detail/ExperimentTab/LeaderboardStates";
import DatasetHeaderBar from "../DatasetHeaderBar";

const DATASET_ID = "55555555-5555-4555-8555-555555555555";
const DETAIL_URL = endpoints.develop.getDatasetDetail(DATASET_ID);

const fixture = vi.hoisted(() => ({
  page: null,
  listItems: [],
  details: { data: { name: "Synthetic evals" } },
  get: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => fixture.get(...args),
    },
  };
});
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: () => {},
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children, title, show }) => (
    <div>
      {show ? <div data-testid="tooltip-copy">{title}</div> : null}
      {children}
    </div>
  ),
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: (id) => id !== "exp.new.kindMenu",
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { edit: true, run: true, download: true, manage: false },
    reason: () => null,
  }),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: () => {} }));
vi.mock("src/sections/develop/hooks/useDatasetsList", () => ({
  useDatasetsList: () => ({ data: { items: fixture.listItems } }),
}));
vi.mock("src/sections/develop/organize/useDatasetDetails", () => ({
  useDatasetDetails: () => fixture.details,
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/api/develop/dataset-access", () => ({
  useRequestDatasetAccess: () => ({ mutate: () => {}, isPending: false }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows", dataset: { kind: "rows" } }),
}));
vi.mock("src/sections/common/RunSources/useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => null,
}));
vi.mock("src/sections/common/RunSources/SourceCards", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/ExperimentTab/useOpenSource", () => ({
  default: () => vi.fn(),
}));
vi.mock("src/sections/develop/DuplicateDataset/DuplicateDataset", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/DatasetSelectDropDown", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/CompareDatasetDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: () => null,
}));
vi.mock("../DatasetSettingsDialog", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/Versions/DatasetVersionChip",
  () => ({ default: () => null }),
);
vi.mock("src/sections/develop-detail/DevelopBar/ShareDatasetDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/DevelopBar/ScenariosLine", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/AddData/SavedSourcesChip", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/AddData/KbChangesBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  default: () => null,
}));

const viewOf = () => ({
  query: { data: {}, isLoading: false, isError: false, refetch: vi.fn() },
  datasetId: DATASET_ID,
  allRuns: [],
  runs: [],
  version: "all",
  q: "",
  activeFilters: [],
  setQ: vi.fn(),
  setFilters: vi.fn(),
  setVersion: vi.fn(),
});

const originalMatchMedia = window.matchMedia;
let client;

function mountPage({ tab = "experiments", withLeaderboard = true } = {}) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/dashboard/develop/:dataset"
          element={
            <>
              <DatasetHeaderBar currentTab={tab} />
              {withLeaderboard ? (
                <LeaderboardShell view={viewOf()} onClearFilters={vi.fn()} />
              ) : null}
            </>
          }
        />
      </Routes>
    </QueryClientProvider>,
    { route: `/dashboard/develop/${DATASET_ID}?tab=${tab}` },
  );
}

beforeEach(() => {
  installViewport(1440);
  fixture.page = {
    table: [{ row_id: "row-1" }],
    metadata: { total_rows: 1 },
  };
  fixture.listItems = [
    { id: DATASET_ID, name: "Synthetic evals", numberOfDatapoints: 1 },
  ];
  fixture.details = { data: { name: "Synthetic evals" } };
  fixture.get.mockReset();
  fixture.get.mockImplementation((url) => {
    if (url === DETAIL_URL) {
      return Promise.resolve({ data: { result: fixture.page } });
    }
    return Promise.resolve({ data: {} });
  });
  useDatasetOriginStore.setState({ processingComplete: false });
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  client?.clear();
  client = undefined;
  useDatasetOriginStore.setState({ processingComplete: false });
  window.matchMedia = originalMatchMedia;
});

describe("DatasetHeaderBar readiness on the Experiments tab", () => {
  it("enables header New experiment with no processing text for a finished synthetic dataset on the Experiments tab", async () => {
    fixture.page = {
      table: [{ row_id: "row-1" }],
      metadata: { total_rows: 1 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 100,
    };
    mountPage({ tab: "experiments", withLeaderboard: true });

    await waitFor(() =>
      expect(useDatasetOriginStore.getState().processingComplete).toBe(true),
    );
    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeEnabled();
    expect(screen.getByTestId("empty-run-in-product")).toBeEnabled();
    expect(screen.queryByTestId("new-experiment-disabled-reason")).toBeNull();
    expect(screen.queryByText(/Rows are still processing/i)).toBeNull();
  });

  it("keeps the default tooltip with no zero-row reason when page-0 is absent and the dataset is outside the first 100 list items", () => {
    fixture.listItems = Array.from({ length: 100 }, (_, i) => ({
      id: `other-${i}`,
      name: `Other ${i}`,
      numberOfDatapoints: 5,
    }));
    mountPage({ tab: "summary", withLeaderboard: false });

    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeDisabled();
    expect(screen.queryByTestId("new-experiment-disabled-reason")).toBeNull();
    expect(screen.queryByText(/Add at least one row/i)).toBeNull();
    expect(screen.getByRole("link", { name: "Read more" })).toBeInTheDocument();
  });

  it("names the zero-row reason when the dataset's own page-0 read has zero rows", async () => {
    fixture.listItems = [
      { id: DATASET_ID, name: "Synthetic evals", numberOfDatapoints: 0 },
    ];
    fixture.page = {
      table: [],
      metadata: { total_rows: 0 },
    };
    mountPage({ tab: "experiments", withLeaderboard: true });

    const reason = await screen.findByTestId("new-experiment-disabled-reason");
    expect(reason).toHaveTextContent(
      "Add at least one row on the Data tab before running an experiment.",
    );
    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeDisabled();
  });

  it("shows the processing reason while synthetic rows generate and enables header New experiment once ready", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    useDatasetOriginStore.setState({ processingComplete: true });
    fixture.page = {
      table: [{ row_id: "row-1" }],
      metadata: { total_rows: 1 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 40,
    };
    mountPage({ tab: "experiments", withLeaderboard: true });

    const reason = await screen.findByTestId("new-experiment-disabled-reason");
    expect(reason).toHaveTextContent(
      "Rows are still processing. You can run an experiment once they are ready.",
    );
    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeDisabled();

    fixture.page = {
      table: [{ row_id: "row-1" }, { row_id: "row-2" }],
      metadata: { total_rows: 2 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 100,
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "New experiment" }),
      ).toBeEnabled(),
    );
    expect(screen.queryByTestId("new-experiment-disabled-reason")).toBeNull();
    expect(screen.queryByText(/Rows are still processing/i)).toBeNull();
    await waitFor(() =>
      expect(useDatasetOriginStore.getState().processingComplete).toBe(true),
    );
  });
});

describe("DatasetHeaderBar name when the details read fails", () => {
  it("falls back to the dataset list's name", () => {
    fixture.details = { data: undefined, isError: true };
    fixture.listItems = [
      { id: DATASET_ID, name: "Customer chats", numberOfDatapoints: 1 },
    ];
    mountPage({ tab: "summary", withLeaderboard: false });

    expect(
      screen.getByLabelText("Dataset Customer chats. Click to copy the name."),
    ).toHaveTextContent("Customer chats");
  });
});
