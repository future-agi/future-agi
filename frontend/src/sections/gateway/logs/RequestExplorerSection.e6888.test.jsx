import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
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
        <GatewayContext.Provider value={{ gatewayId: "gw-1" }}>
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
const { gatewayConfig } = vi.hoisted(() => ({
  gatewayConfig: { current: { data: undefined } },
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => gatewayConfig.current,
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
  gatewayConfig.current = { data: undefined };
  window.localStorage.clear();
  axiosInstance.get.mockReset();
  axiosInstance.get.mockImplementation(async (url) => {
    if (url === "/volume") return { data: { result: { series: [] } } };
    return { data: { result: { results: [ROW], count: 1 } } };
  });
  window.history.pushState({}, "", "/dashboard/gateway/logs");
});

// The quick tabs hold the four everyday views. Cache hit, Guardrail triggered
// and Fallback used live in the Filters panel, where a feature the gateway
// does not run shows a truthful off state: disabled, saying so, not hidden.
describe("Logs flags show an off state in the Filters panel (E688-8)", () => {
  const quickGroup = () => screen.getByRole("group", { name: "Quick filters" });
  const openFilters = async () => {
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: /^Filters/ }));
    return within(
      (await screen.findByText("Flags")).closest(".MuiDrawer-paper"),
    );
  };

  it("keeps the quick tabs to All, Errors, Denied and Slow", async () => {
    render(<Page />);
    await screen.findByTestId("ag-grid");
    expect(
      within(quickGroup())
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["All", "Errors", "Denied", "Slow > 1 s"]);
  });

  it("shows cache off, disabled, when the gateway runs no cache", async () => {
    gatewayConfig.current = { data: { cache: { enabled: false } } };
    render(<Page />);
    await screen.findByTestId("ag-grid");
    const panel = await openFilters();
    expect(panel.getByText("cache off")).toBeInTheDocument();
    expect(panel.getByRole("combobox", { name: "Cache hit" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("shows guardrails off, disabled, when the guardrail pipeline is off", async () => {
    gatewayConfig.current = {
      data: { guardrail_pipeline: { enabled: false } },
    };
    render(<Page />);
    await screen.findByTestId("ag-grid");
    const panel = await openFilters();
    expect(panel.getByText("guardrails off")).toBeInTheDocument();
    expect(
      panel.getByRole("combobox", { name: "Guardrail triggered" }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("offers Cache hit, Guardrail triggered and Fallback used when they run", async () => {
    gatewayConfig.current = {
      data: { cache: { enabled: true }, guardrail_pipeline: { enabled: true } },
    };
    render(<Page />);
    await screen.findByTestId("ag-grid");
    const panel = await openFilters();
    for (const name of ["Cache hit", "Guardrail triggered", "Fallback used"]) {
      expect(panel.getByRole("combobox", { name })).not.toHaveAttribute(
        "aria-disabled",
      );
    }
  });
});
