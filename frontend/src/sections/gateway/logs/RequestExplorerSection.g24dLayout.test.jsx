import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  screen,
  userEvent,
  within,
  waitFor,
} from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { BUILTIN_COLUMNS } from "./columns/columnModel";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import RequestExplorerSection from "./RequestExplorerSection";
import { GatewayContext } from "../context/GatewayContext";

const Page = () => {
  const [client] = React.useState(
    () => new QueryClient({ defaultOptions: { queries: { retry: false } } }),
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
  columns: BUILTIN_COLUMNS,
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

vi.mock("./columns/useRequestColumns", () => ({
  default: () => columnsState,
}));
// A phone: the window is below sm.
vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: (query, key) => query === "down" && key === "sm",
}));
vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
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

const ROW = {
  id: "r1",
  request_id: "req-1",
  model: "gpt-4o",
  provider: "openai",
  status_code: 200,
  latency_ms: 10,
  cost: "0.001",
  started_at: new Date(2026, 4, 21, 10, 1, 0, 42).toISOString(),
  metadata: null,
};

beforeEach(() => {
  window.localStorage.clear();
  axiosInstance.get.mockReset();
  axiosInstance.get.mockImplementation(async (url) => {
    if (url === "/volume") return { data: { result: { series: [] } } };
    return { data: { result: { results: [ROW], count: 1 } } };
  });
  window.history.pushState({}, "", "/dashboard/gateway/logs");
});

describe("Logs time range tooltip on a phone", () => {
  it("does not open a hint over the Time range select and the Filters row", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await screen.findByTestId("ag-grid");
    await user.hover(screen.getByRole("combobox", { name: "Time range" }));
    await new Promise((r) => setTimeout(r, 700));
    expect(
      screen.queryByText("Applies a fixed time window ending now"),
    ).toBeNull();
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
