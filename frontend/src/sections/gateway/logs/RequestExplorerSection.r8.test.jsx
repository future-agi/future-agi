import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { handleError } from "src/utils/queryErrorHandler";
import { HelmetProvider } from "react-helmet-async";
import RequestExplorerSection from "./RequestExplorerSection";
import { GatewayContext } from "../context/GatewayContext";

const Page = () => {
  const [client] = React.useState(
    () =>
      new QueryClient({
        // The app's own handler: it toasts a failed read the page does not
        // report itself.
        queryCache: new QueryCache({ onError: handleError }),
        defaultOptions: { queries: { retry: false } },
      }),
  );
  return (
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <GatewayContext.Provider value={{ gatewayId: null }}>
          <RequestExplorerSection />
        </GatewayContext.Provider>
      </QueryClientProvider>
    </HelmetProvider>
  );
};

const columnsState = {
  columns: [],
  pickerEntries: { builtin: [], custom: [] },
  stale: [],
  visibleCount: 10,
  totalCount: 10,
  atCap: false,
  storageKey: "agentcc.requestLogs.columns.v1:user-a:org-1:requests",
  declarationStatus: "success",
  declarationsAvailable: true,
  declarationsFetching: false,
  reservedDeclared: false,
  unavailableCustomCount: 0,
  toggle: vi.fn(),
  move: vi.fn(),
  remove: vi.fn(),
  reset: vi.fn(),
  retryDeclarations: vi.fn(),
};

const { mockUseRequestColumns, table } = vi.hoisted(() => ({
  mockUseRequestColumns: vi.fn(),
  table: { props: null },
}));

// The page asks which breakpoint it is on; a restored matchMedia stub has no answer.
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("./columns/useRequestColumns", () => ({
  default: (...args) => mockUseRequestColumns(...args),
}));

vi.mock("./RequestTable", async (importOriginal) => {
  const { default: ActualTable } = await importOriginal();
  return {
    default: (props) => {
      table.props = props;
      return table.real ? (
        <ActualTable {...props} />
      ) : (
        <div data-testid="request-table">{props.columns.length} columns</div>
      );
    },
  };
});
vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));

vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("./FilterPanel", async (importOriginal) => {
  const { default: ActualPanel } = await importOriginal();
  return {
    default: (props) => (table.real ? <ActualPanel {...props} /> : null),
  };
});
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));
vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: {} }),
}));

vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayControlHidden: () => false,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    gateway: {
      requestLogExport: "/export",
      requestLogs: "/logs",
      requestLogSearch: "/search",
      requestLogVolume: "/volume",
      requestLogDetail: (id) => `/details/${id}`,
    },
  },
}));

beforeEach(() => {
  enqueueSnackbar.mockClear();
  mockUseRequestColumns.mockReset();
  mockUseRequestColumns.mockReturnValue(columnsState);
  window.localStorage.clear();
  table.real = true;
  axiosInstance.get.mockReset();
  window.history.pushState({}, "", "/dashboard/gateway/logs");
});

afterEach(() => {
  vi.restoreAllMocks();
});

// A10/A15: one failure, one notice. When the list cannot be read, the page
// says so once, in the list's tile with Try again: no toast, and no second
// error line on the volume chart.
describe("Logs request failed", () => {
  it("shows one error message with Try again, not a toast or a chart error too", async () => {
    axiosInstance.get.mockRejectedValue({
      statusCode: 500,
      result: { detail: "Internal server error" },
    });
    render(<Page />);
    expect(
      await screen.findByText("Request logs could not be loaded"),
    ).toBeInTheDocument();
    // Let every failed read settle.
    await new Promise((resolve) => setTimeout(resolve, 100));
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(
      screen.queryByText("Request volume could not be loaded."),
    ).not.toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Try again" })).toHaveLength(
      1,
    );
  });

  it("keeps the volume chart when the list loads", async () => {
    axiosInstance.get.mockResolvedValue({
      data: {
        result: {
          results: [{ id: "a", started_at: "2026-11-24T03:50:12Z" }],
          count: 1,
          series: [],
        },
      },
    });
    render(<Page />);
    const volume = await screen.findByTestId("request-volume");
    expect(
      await within(volume).findByText(/^Requests per /),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Request logs could not be loaded"),
    ).not.toBeInTheDocument();
  });
});

// D2: an empty list is one tile with one line; the volume chart above it
// does not repeat "No requests in this window."
describe("Logs empty list", () => {
  it("shows the empty tile without an empty volume chart above it", async () => {
    axiosInstance.get.mockResolvedValue({
      data: { result: { results: [], count: 0, series: [] } },
    });
    render(<Page />);
    expect(await screen.findByText("No requests yet")).toBeInTheDocument();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(
      screen.queryByText("No requests in this window."),
    ).not.toBeInTheDocument();
  });
});
