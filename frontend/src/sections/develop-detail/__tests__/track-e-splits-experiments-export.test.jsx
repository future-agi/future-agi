/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  updateSplit: vi.fn(),
  deleteSplit: vi.fn(),
  createSplit: vi.fn(),
  openSource: vi.fn(),
  snack: vi.fn(),
  access: {
    can: { view: true, edit: true, run: true, manage: true, download: true },
    status: "ready",
    reason: () => null,
  },
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mocks.get(...args),
      post: vi.fn(),
      put: vi.fn(),
    },
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.snack,
}));
vi.mock("src/api/develop/dataset-splits", () => ({
  useDatasetSplits: () => ({
    data: {
      splits: [
        {
          id: "s1",
          name: "train",
          color: "info",
          description: "desc",
          row_count: 2,
        },
      ],
      no_split_count: 0,
    },
    isPending: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useUpdateSplit: () => ({ mutate: mocks.updateSplit }),
  useDeleteSplit: () => ({ mutateAsync: mocks.deleteSplit, isPending: false }),
  useCreateSplit: () => ({ mutateAsync: mocks.createSplit, isPending: false }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../DataTab/Splits/TrainingSetDialog", () => ({
  TrainingSetButton: () => <button>Training set</button>,
}));
vi.mock("../DataTab/Splits/AssignSplitsMenu", () => ({
  SPLIT_NAME_RE: /^[a-z0-9._-]+$/,
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => mocks.access,
}));
vi.mock("../DataTab/DataGrid/useDataGridView", () => ({
  useDataGridView: () => ({ splitIds: [], setSplitIds: vi.fn() }),
  useDataGridViewStore: { getState: () => ({}) },
}));

import ManageSplitsDialog from "../DataTab/Splits/ManageSplitsDialog";
import SplitFilterButton from "../DataTab/Splits/SplitFilterButton";
import { useManageSplitsStore } from "../DataTab/Splits/splitStores";
import {
  dedupeParquetColumns,
  datasetFile,
} from "src/sections/common/export/datasetExport";
import { DatasetExportDialog } from "src/sections/common/export/ExportDialog";

const theme = createTheme({ palette: palette("light") });

beforeEach(() => {
  vi.clearAllMocks();
  mocks.access = {
    can: { view: true, edit: true, run: true, manage: true, download: true },
    status: "ready",
    reason: () => null,
  };
  useManageSplitsStore.setState({ open: false });
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});
afterEach(() => {
  cleanup();
  useManageSplitsStore.setState({ open: false });
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

describe("Track E Splits Viewer gate & Export fixes", () => {
  it("ManageSplitsDialog disables all write controls for Viewers", () => {
    useManageSplitsStore.setState({ open: true });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <AuthContext.Provider value={{ authenticated: true, role: "Viewer" }}>
        <ThemeProvider theme={theme}>
          <QueryClientProvider client={client}>
            <ManageSplitsDialog datasetId="ds-1" />
          </QueryClientProvider>
        </ThemeProvider>
      </AuthContext.Provider>,
    );

    expect(screen.getByDisplayValue("train")).toBeDisabled();
    expect(screen.getByDisplayValue("desc")).toBeDisabled();
    expect(screen.getByLabelText("Change colour")).toBeDisabled();
    expect(screen.getByLabelText("Delete train")).toBeDisabled();
    expect(
      screen.getByPlaceholderText("New split name, e.g. edge-cases"),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Create split" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Training set" })).toBeNull();
  });

  it("ManageSplitsDialog fails closed when dataset access is unavailable", () => {
    mocks.access = {
      can: {
        view: false,
        edit: false,
        run: false,
        manage: false,
        download: false,
      },
      status: "unavailable",
      unavailable: true,
      reason: () => "Access could not be verified.",
    };
    useManageSplitsStore.setState({ open: true });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <AuthContext.Provider value={{ authenticated: true, role: "Owner" }}>
        <ThemeProvider theme={theme}>
          <QueryClientProvider client={client}>
            <ManageSplitsDialog datasetId="ds-1" />
          </QueryClientProvider>
        </ThemeProvider>
      </AuthContext.Provider>,
    );

    expect(screen.getByDisplayValue("train")).toBeDisabled();
    expect(screen.getByLabelText("Delete train")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Create split" })).toBeDisabled();
  });

  it("SplitFilterButton fails closed when access is missing/undefined", () => {
    setLaunchOverrideForTest({ launch: false });
    // Rendering outside QueryClientProvider passes access=null into SplitFilterButtonInner.
    render(
      <AuthContext.Provider value={{ authenticated: true, role: "Owner" }}>
        <ThemeProvider theme={theme}>
          <SplitFilterButton datasetId="ds-1" />
        </ThemeProvider>
      </AuthContext.Provider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "All splits" }));
    expect(
      screen.getByRole("button", { name: "Manage splits…" }),
    ).toBeDisabled();
  });

  it("dedupeParquetColumns suffixes duplicate column labels and builds valid Parquet bytes", () => {
    const deduped = dedupeParquetColumns([
      { key: "u:1", label: "score" },
      { key: "g:2", label: "score" },
      { key: "g:3", label: "score" },
    ]);
    expect(deduped.map((c) => c.label)).toEqual([
      "score",
      "score_2",
      "score_3",
    ]);

    const file = datasetFile({
      format: "parquet",
      flat: [
        { key: "u:1", label: "score" },
        { key: "g:2", label: "score" },
      ],
      typedRows: [{ "u:1": "a", "g:2": "b" }],
      nameParts: ["dup-cols"],
    });
    expect(file.data).toBeInstanceOf(Uint8Array);
    // Parquet magic header/footer "PAR1"
    expect(new TextDecoder().decode(file.data.slice(0, 4))).toBe("PAR1");
    expect(new TextDecoder().decode(file.data.slice(-4))).toBe("PAR1");
    const decoded = new TextDecoder("latin1").decode(file.data);
    expect(decoded).toContain("score_2");
  });

  it("ExportDialog hides empty Version select when 0 versions exist and explains empty dataset", async () => {
    setRealBackendForTests(false);
    setLaunchOverrideForTest({ launch: false });
    mocks.get.mockImplementation((url) => {
      if (String(url).includes("/versions/")) {
        return Promise.resolve({ data: { result: { versions: [] } } });
      }
      if (String(url).includes("/splits/")) {
        return Promise.resolve({ data: { result: { splits: [] } } });
      }
      return Promise.resolve({
        data: {
          result: {
            column_config: [{ id: "c1", name: "input", origin_type: "OTHERS" }],
            table: [],
            metadata: { total_rows: 0, dataset_name: "Empty DS" },
          },
        },
      });
    });

    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <MemoryRouter initialEntries={["/dashboard/develop/ds-empty"]}>
            <Routes>
              <Route
                path="/dashboard/develop/:dataset"
                element={
                  <DatasetExportDialog
                    open
                    onClose={vi.fn()}
                    datasetId="ds-empty"
                    datasetName="Empty DS"
                  />
                }
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    expect(
      await screen.findByTestId("export-empty-reason"),
    ).toHaveTextContent("This dataset has no rows to download.");
    expect(screen.queryByTestId("export-version")).toBeNull();
    expect(screen.getByTestId("export-download")).toBeDisabled();
    expect(screen.getByTestId("export-safe-spreadsheets")).toBeChecked();
  });
});
