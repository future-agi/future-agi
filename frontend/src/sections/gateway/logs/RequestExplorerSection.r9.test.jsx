import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent } from "@testing-library/react";
import { render, screen, userEvent } from "src/utils/test-utils";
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

// Custom opens a short range form, not the long Filters drawer, and the
// Custom choice reads as selected while a custom range is applied.
describe("Logs custom time range", () => {
  beforeEach(() => {
    axiosInstance.get.mockResolvedValue({
      data: { result: { results: [], count: 0, total: 0 } },
    });
  });

  it("opens From/To and Apply, not the Filters drawer", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await user.click(screen.getByRole("button", { name: /^Time range:/ }));
    await user.click(
      screen.getByRole("menuitemradio", { name: "Custom range…" }),
    );
    expect(
      await screen.findByRole("dialog", { name: "Custom range" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Filters", { selector: "h6" })).toBeNull();
    expect(screen.queryByText("Model")).toBeNull();
  });

  it("shows Custom as the chosen time range once a custom range applies", () => {
    window.history.pushState(
      {},
      "",
      "/dashboard/gateway/logs?startedAfter=2026-11-20T10:00:00.000Z&startedBefore=2026-11-20T13:00:00.000Z",
    );
    render(<Page />);
    fireEvent.click(screen.getByRole("button", { name: /^Time range:/ }));
    expect(
      screen.getByRole("menuitemradio", { name: "Custom range…" }),
    ).toHaveAttribute("aria-checked", "true");
  });

  it("does not show Custom as chosen for a Last hour window", () => {
    window.history.pushState(
      {},
      "",
      "/dashboard/gateway/logs?startedAfter=2026-11-20T10:00:00.000Z&startedBefore=2026-11-20T11:00:00.000Z",
    );
    render(<Page />);
    expect(
      screen.getByRole("button", { name: "Time range: Last hour" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /^Time range:/ }));
    expect(
      screen.getByRole("menuitemradio", { name: "Custom range…" }),
    ).toHaveAttribute("aria-checked", "false");
  });
});

// Below 640 px the list is cards, which show no chosen columns: the Columns
// chooser is not offered there, so it never looks like it does nothing.
describe("Logs Columns chooser on cards", () => {
  const original = window.matchMedia;
  afterEach(() => {
    window.matchMedia = original;
  });

  it("is not offered while the list shows cards", () => {
    axiosInstance.get.mockResolvedValue({
      data: { result: { results: [], count: 0 } },
    });
    window.matchMedia = (query) => ({
      matches: query === "(max-width:639.95px)",
      addEventListener: () => {},
      removeEventListener: () => {},
    });
    render(<Page />);
    expect(screen.queryByRole("button", { name: "Columns" })).toBeNull();
  });

  it("is offered on the table", () => {
    axiosInstance.get.mockResolvedValue({
      data: { result: { results: [], count: 0 } },
    });
    render(<Page />);
    expect(screen.getByRole("button", { name: "Columns" })).toBeInTheDocument();
  });
});
