import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import { SAVED_VIEWS_KEY } from "./savedViews";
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

const params = () => new URLSearchParams(window.location.search);

beforeEach(() => {
  enqueueSnackbar.mockClear();
  mockUseRequestColumns.mockReset();
  mockUseRequestColumns.mockReturnValue(columnsState);
  window.localStorage.clear();
  table.real = false;
  axiosInstance.get.mockReset();
  axiosInstance.get.mockResolvedValue({
    data: { result: { results: [], count: 0, series: [] } },
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

// Raw ids (A6): a deep link from a key or a session puts an id filter on the
// page; its chip names the filter, and the id sits behind Copy reference.
describe("Applied id filter chips", () => {
  it("names a key or session filter without its id and copies the id", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const KEY_ID = "3f2a9c1d-7b4e-4a6f-9d2c-8e1f0a5b7c3d";
    window.history.pushState(
      {},
      "",
      `/dashboard/gateway/logs?session_id=sess-1&api_key_id=${KEY_ID}`,
    );
    render(<Page />);
    const list = screen.getByRole("list", { name: "Applied filters" });
    const applied = within(list);
    expect(applied.getByText("Session: this session")).toBeInTheDocument();
    expect(applied.getByText("API key: this key")).toBeInTheDocument();
    expect(list.textContent).not.toContain(KEY_ID);
    expect(list.textContent).not.toContain("sess-1");
    expect(
      applied.getByRole("button", { name: "Remove API key: this key" }),
    ).toBeInTheDocument();
    await user.click(
      applied.getByRole("button", { name: "Copy key reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(KEY_ID);
    expect(
      applied.getByRole("button", { name: "Copy session reference" }),
    ).toBeInTheDocument();
    expect(params().get("api_key_id")).toBe(KEY_ID);
  });

  it("shows the start time a filter needs, and drops it with that filter", async () => {
    const user = userEvent.setup();
    window.history.pushState(
      {},
      "",
      "/dashboard/gateway/logs?step=plan&model=gpt-4o",
    );
    render(<Page />);
    const applied = within(
      screen.getByRole("list", { name: "Applied filters" }),
    );
    expect(applied.getByText(/^From: /)).toBeInTheDocument();
    // The API needs it: there is nothing to remove but the filter itself.
    expect(applied.queryByRole("button", { name: /^Remove From/ })).toBeNull();
    await user.click(
      applied.getByRole("button", { name: "Remove Step: plan" }),
    );
    expect(Object.fromEntries(params())).toEqual({ model: "gpt-4o" });
    expect(applied.queryByText(/^From: /)).toBeNull();
  });

  it("names a run filter without its id and copies the id", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const RUN_ID = "3f2a9c1d-7b4e-4a6f-9d2c-8e1f0a5b7c3d";
    window.history.pushState(
      {},
      "",
      `/dashboard/gateway/logs?run_id=${RUN_ID}`,
    );
    render(<Page />);
    const list = screen.getByRole("list", { name: "Applied filters" });
    expect(within(list).getByText("Run: this run")).toBeInTheDocument();
    expect(list.textContent).not.toContain(RUN_ID);
    await user.click(
      within(list).getByRole("button", { name: "Copy run reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(RUN_ID);
  });
});

// D4: the confirmation names the thing in its title and says the consequence
// in one sentence, without asking the question again.
describe("Replace saved filter confirmation", () => {
  it("states the consequence once, not a second question", async () => {
    const user = userEvent.setup();
    window.localStorage.setItem(
      SAVED_VIEWS_KEY,
      JSON.stringify([{ name: "Shared", query: "model=original" }]),
    );
    window.history.pushState({}, "", "/dashboard/gateway/logs?is_error=true");
    render(<Page />);
    await user.click(screen.getByRole("button", { name: "Saved filters" }));
    await user.click(
      screen.getByRole("menuitem", { name: "Save current filters" }),
    );
    await user.type(screen.getByLabelText("Name"), "Shared");
    await user.click(screen.getByRole("button", { name: "Save" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Replace saved filter Shared?",
    });
    expect(dialog).toHaveTextContent(
      "Its filters in this browser are replaced with the current ones.",
    );
    expect(dialog.textContent).not.toMatch(/Replace its filters/);
  });
});
