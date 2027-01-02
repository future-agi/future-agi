// A brand-new dataset's Experiments tab puts the in-product run first with a
// plain primary button before the secondary run cards (including Your code),
// enforces role and run access, follows card visibility/availability, polls
// while rows are arriving, and keeps synthetic processingComplete in step with
// the dataset header.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { render as rtlRender } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { availabilityOfReport } from "src/sections/common/RunSources/runSourceAvailability";
import { useDatasetOriginStore } from "../../states";
import { LeaderboardShell } from "../LeaderboardStates";

const harness = vi.hoisted(() => ({
  availability: null,
  openSource: vi.fn(),
  kind: "rows",
  dataset: { kind: "rows", row_count: 3 },
  role: "Owner",
  canRun: true,
  runReason: null,
  kindMenuShown: true,
  page: null,
  get: vi.fn(),
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: (id) =>
    id === "exp.new.kindMenu" ? harness.kindMenuShown : true,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: harness.role }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { run: harness.canRun },
    reason: () => harness.runReason,
  }),
}));
vi.mock("src/sections/common/RunSources/useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => harness.availability,
}));
vi.mock("../useOpenSource", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => harness.openSource,
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({
    kind: harness.kind,
    dataset: harness.dataset,
  }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => harness.get(...args),
    },
  };
});
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/api/experiment/use-get-agents", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetListOfAgents: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock(
  "src/sections/common/RunSources/graphModels-g2",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useGraphModels: () => ({ data: {}, isLoading: false }),
    withGraphModels: (graphs) => graphs,
  }),
);
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSources/BundledIcon", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/common/RunSources/SourceLogo",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
vi.mock(
  "src/sections/common/Connect/ConnectionPill",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
/* eslint-disable react/prop-types */
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
/* eslint-enable react/prop-types */

const YES = { available: true, reason: null };
const NO = (reason) => ({ available: false, reason });
const ready = (sources = {}) =>
  availabilityOfReport({
    workspace_id: "00000000-0000-4000-8000-000000000001",
    sources: {
      prompt: YES,
      agent: YES,
      http: YES,
      a2a: NO("A2A experiments are not built in this release."),
      mcp_tool: NO("MCP tool experiments are not built in this release."),
      ...sources,
    },
  });

const DATASET_ID = "ds-new-1";
const DETAIL_URL = endpoints.develop.getDatasetDetail(DATASET_ID);
const detailReads = () =>
  harness.get.mock.calls.filter(([url]) => url === DETAIL_URL);

const viewOf = (overrides = {}) => ({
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
  ...overrides,
});

const theme = createTheme({ palette: palette("light") });
const LocationProbe = () => {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
};

let client;

function renderWithQuery(props = {}) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return rtlRender(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={[`/dashboard/develop/${DATASET_ID}?tab=experiments`]}
        >
          <Routes>
            <Route
              path="/dashboard/develop/:dataset"
              element={
                <>
                  <LeaderboardShell
                    view={viewOf()}
                    onClearFilters={vi.fn()}
                    {...props}
                  />
                  <LocationProbe />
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
  harness.availability = ready();
  harness.kind = "rows";
  harness.dataset = { kind: "rows", row_count: 3 };
  harness.role = "Owner";
  harness.canRun = true;
  harness.runReason = null;
  harness.kindMenuShown = true;
  harness.page = { table: [{ row_id: "row-1" }], metadata: { total_rows: 1 } };
  harness.openSource.mockReset();
  harness.get.mockReset();
  harness.get.mockImplementation((url) => {
    if (url === DETAIL_URL) {
      return Promise.resolve({ data: { result: harness.page } });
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
});

describe("new dataset Experiments tab entry", () => {
  it("shows the in-product Run experiment button first before the secondary cards and starts the prompt flow", () => {
    render(<LeaderboardShell view={viewOf()} onClearFilters={vi.fn()} />);

    const primarySection = screen.getByTestId("empty-in-product-run");
    const runButton = within(primarySection).getByRole("button", {
      name: "Run experiment",
    });
    const sourceCards = screen.getByTestId("source-cards");
    const yourCodeCard = screen.getByTestId("source-card-code");

    expect(primarySection).toBeVisible();
    expect(runButton).toBeEnabled();
    expect(
      primarySection.compareDocumentPosition(sourceCards) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      runButton.compareDocumentPosition(yourCodeCard) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByTestId("empty-run-requirement")).toBeNull();
    expect(screen.queryByTestId("empty-add-rows")).toBeNull();

    fireEvent.click(runButton);
    expect(harness.openSource).toHaveBeenCalledExactlyOnceWith({
      cardId: "prompt",
    });
  });

  it("starts the agent graph flow from the primary button on a task suite dataset", () => {
    harness.kind = "task_suite";
    harness.dataset = { kind: "task_suite", row_count: 4 };
    render(<LeaderboardShell view={viewOf()} onClearFilters={vi.fn()} />);

    fireEvent.click(screen.getByTestId("empty-run-in-product"));
    expect(harness.openSource).toHaveBeenCalledExactlyOnceWith({
      cardId: "agent",
    });
  });

  it("falls back to prompt on a task suite when the agent card is hidden", () => {
    harness.kind = "task_suite";
    harness.dataset = { kind: "task_suite", row_count: 4 };
    harness.kindMenuShown = false;
    render(<LeaderboardShell view={viewOf()} onClearFilters={vi.fn()} />);

    fireEvent.click(screen.getByTestId("empty-run-in-product"));
    expect(harness.openSource).toHaveBeenCalledExactlyOnceWith({
      cardId: "prompt",
    });
  });

  it("omits the in-product run banner when no in-app card is available", () => {
    harness.availability = ready({
      prompt: NO("Prompt runs are unavailable on this server."),
      agent: NO("Agent graph runs are unavailable on this server."),
    });
    render(<LeaderboardShell view={viewOf()} onClearFilters={vi.fn()} />);

    expect(screen.queryByTestId("empty-in-product-run")).toBeNull();
    expect(screen.queryByTestId("empty-run-in-product")).toBeNull();
  });

  it("shows the row requirement and an Add rows button when a brand-new dataset has zero rows", () => {
    harness.dataset = { kind: "rows", row_count: 0 };
    const onGoToData = vi.fn();
    render(
      <LeaderboardShell
        view={viewOf()}
        onClearFilters={vi.fn()}
        onGoToData={onGoToData}
      />,
    );

    const requirement = screen.getByTestId("empty-run-requirement");
    expect(requirement).toHaveTextContent(
      "Add at least one row before running an experiment. Add or import rows on the Data tab, then return here to run.",
    );
    const runButton = screen.getByTestId("empty-run-in-product");
    expect(runButton).toBeDisabled();
    expect(runButton).toHaveAccessibleDescription(
      "Add at least one row before running an experiment. Add or import rows on the Data tab, then return here to run.",
    );

    const addRowsButton = screen.getByTestId("empty-add-rows");
    expect(addRowsButton).toHaveTextContent("Add rows");
    expect(addRowsButton).toBeEnabled();
    fireEvent.click(addRowsButton);
    expect(onGoToData).toHaveBeenCalledTimes(1);
    expect(harness.openSource).not.toHaveBeenCalled();
  });

  it("reads zero rows from the dataset page query and navigates to the Data tab from Add rows", async () => {
    harness.dataset = { kind: "rows" };
    harness.page = { table: [], metadata: { total_rows: 0 } };
    renderWithQuery();

    const requirement = await screen.findByTestId("empty-run-requirement");
    expect(requirement).toHaveTextContent(
      "Add at least one row before running an experiment.",
    );
    expect(screen.getByTestId("empty-run-in-product")).toBeDisabled();

    fireEvent.click(screen.getByTestId("empty-add-rows"));
    expect(screen.getByTestId("location")).toHaveTextContent(
      `/dashboard/develop/${DATASET_ID}?tab=data`,
    );
  });

  it("shows a processing requirement while synthetic rows are still generating", async () => {
    useDatasetOriginStore.setState({ processingComplete: true });
    harness.dataset = { kind: "rows" };
    harness.page = {
      table: [],
      metadata: { total_rows: 0 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 40,
    };
    renderWithQuery();

    const requirement = await screen.findByTestId("empty-run-requirement");
    expect(requirement).toHaveTextContent(
      "Rows are still processing. You can run an experiment here as soon as they are ready.",
    );
    expect(screen.getByTestId("empty-run-in-product")).toBeDisabled();
    expect(screen.queryByTestId("empty-add-rows")).toBeNull();
    await waitFor(() =>
      expect(useDatasetOriginStore.getState().processingComplete).toBe(false),
    );
  });

  it("enables Run experiment and marks processing complete for a finished synthetic dataset", async () => {
    useDatasetOriginStore.setState({ processingComplete: false });
    harness.dataset = { kind: "rows" };
    harness.page = {
      table: [{ row_id: "row-1" }],
      metadata: { total_rows: 1 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 100,
    };
    renderWithQuery();

    await waitFor(() =>
      expect(useDatasetOriginStore.getState().processingComplete).toBe(true),
    );
    expect(screen.getByTestId("empty-run-in-product")).toBeEnabled();
    expect(screen.queryByTestId("empty-run-requirement")).toBeNull();
  });

  it("polls while synthetic rows are generating and enables Run experiment once ready", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    harness.dataset = { kind: "rows" };
    harness.page = {
      table: [],
      metadata: { total_rows: 0 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 40,
    };
    renderWithQuery();

    const requirement = await screen.findByTestId("empty-run-requirement");
    expect(requirement).toHaveTextContent(
      "Rows are still processing. You can run an experiment here as soon as they are ready.",
    );
    expect(screen.getByTestId("empty-run-in-product")).toBeDisabled();
    const before = detailReads().length;

    harness.page = {
      table: [{ row_id: "row-1" }, { row_id: "row-2" }],
      metadata: { total_rows: 2 },
      synthetic_dataset: true,
      synthetic_dataset_percentage: 100,
    };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });

    await waitFor(() =>
      expect(screen.getByTestId("empty-run-in-product")).toBeEnabled(),
    );
    expect(detailReads().length).toBeGreaterThan(before);
    expect(screen.queryByTestId("empty-run-requirement")).toBeNull();
    await waitFor(() =>
      expect(useDatasetOriginStore.getState().processingComplete).toBe(true),
    );

    const after = detailReads().length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(detailReads()).toHaveLength(after);
  });

  it("disables Run experiment with the Viewer reason for a Viewer", () => {
    harness.role = "Viewer";
    harness.dataset = { kind: "rows", row_count: 0 };
    render(<LeaderboardShell view={viewOf()} onClearFilters={vi.fn()} />);

    const requirement = screen.getByTestId("empty-run-requirement");
    expect(requirement).toHaveTextContent("Viewers can't run experiments");
    const runButton = screen.getByTestId("empty-run-in-product");
    expect(runButton).toBeDisabled();
    expect(runButton).toHaveAccessibleDescription(
      "Viewers can't run experiments",
    );
    expect(screen.queryByTestId("empty-add-rows")).toBeNull();
    fireEvent.click(runButton);
    fireEvent.click(screen.getByTestId("source-card-prompt"));
    fireEvent.keyDown(document, { key: "1" });
    expect(harness.openSource).not.toHaveBeenCalled();
  });

  it("disables Run experiment with the dataset run-access reason when run access is denied", () => {
    harness.role = "Owner";
    harness.canRun = false;
    harness.runReason = "Ask an owner for run access on this dataset.";
    renderWithQuery();

    const requirement = screen.getByTestId("empty-run-requirement");
    expect(requirement).toHaveTextContent(
      "Ask an owner for run access on this dataset.",
    );
    const runButton = screen.getByTestId("empty-run-in-product");
    expect(runButton).toBeDisabled();
    expect(screen.queryByTestId("empty-add-rows")).toBeNull();
    fireEvent.click(runButton);
    fireEvent.click(screen.getByTestId("source-card-prompt"));
    fireEvent.keyDown(document, { key: "1" });
    expect(harness.openSource).not.toHaveBeenCalled();
  });
});
