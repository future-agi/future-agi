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
vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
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

// The time range is one button and its menu (TimeRangeMenu), beside the
// quick filters, not a second row of segments.
const SEGMENT_NAMES = ["Quick filters"];

// 1122 ruling: one-of-many list filters are a segmented control, not ~22px chips.
describe("Logs filters are segmented controls (G2)", () => {
  it.each(SEGMENT_NAMES)(
    "%s is a group of toggle buttons, not chips",
    async (name) => {
      render(<Page />);
      await screen.findByTestId("ag-grid");
      const group = screen.getByRole("group", { name });
      expect(group.className).toMatch(/MuiToggleButtonGroup-root/);
      const buttons = within(group).getAllByRole("button");
      expect(buttons.length).toBeGreaterThan(1);
      buttons
        .filter((b) => b.hasAttribute("aria-pressed"))
        .forEach((b) => {
          expect(b.className).toMatch(/MuiToggleButton-root/);
          expect(b.className).not.toMatch(/MuiChip-root/);
        });
      // every option is a toggle with aria-pressed
      expect(
        buttons.filter((b) => b.hasAttribute("aria-pressed")).length,
      ).toBeGreaterThanOrEqual(name === "Quick filters" ? 4 : 3);
    },
  );

  it("picking Errors presses that segment only", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await screen.findByTestId("ag-grid");
    const group = screen.getByRole("group", { name: "Quick filters" });
    expect(
      within(group).getByRole("button", { name: "All", pressed: true }),
    ).toBeInTheDocument();
    await user.click(within(group).getByRole("button", { name: "Errors" }));
    await waitFor(() =>
      expect(
        within(group).getByRole("button", { name: "Errors", pressed: true }),
      ).toBeInTheDocument(),
    );
    expect(
      within(group).getByRole("button", { name: "All", pressed: false }),
    ).toBeInTheDocument();
  });
});
