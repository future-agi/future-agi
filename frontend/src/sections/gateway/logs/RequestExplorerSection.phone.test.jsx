import React from "react";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  render,
  screen,
  userEvent,
  within,
  waitFor,
} from "src/utils/test-utils";

import { enqueueSnackbar } from "notistack";
import axiosInstance from "src/utils/axios";
import { CARD_QUERY } from "../components/useCardLayout";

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

// At 390 px the two segmented controls clipped ("Fallb", "Last 30 days" off
// screen) and pushed the list down. Below sm each is a compact select, on one
// row with the Custom button.
describe("Logs filters on a phone", () => {
  it("replace the toggle groups with labelled selects", async () => {
    render(<Page />);
    await screen.findByTestId("ag-grid");
    expect(screen.queryByRole("group", { name: "Quick filters" })).toBeNull();
    expect(screen.queryByRole("group", { name: "Time range" })).toBeNull();
    expect(
      screen.getByRole("combobox", { name: "Quick filters" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "Time range" }),
    ).toBeInTheDocument();
  });

  it("sit with the Custom button on one nowrap row", async () => {
    render(<Page />);
    await screen.findByTestId("ag-grid");
    const row = screen.getByTestId("logs-compact-filters");
    expect(
      within(row).getByRole("combobox", { name: "Quick filters" }),
    ).toBeInTheDocument();
    expect(
      within(row).getByRole("combobox", { name: "Time range" }),
    ).toBeInTheDocument();
    expect(
      within(row).getByRole("button", { name: "Custom" }),
    ).toBeInTheDocument();
    expect(getComputedStyle(row).flexWrap).toBe("nowrap");
  });

  it("apply the same quick filter and time window as the segments do", async () => {
    const user = userEvent.setup();
    render(<Page />);
    await screen.findByTestId("ag-grid");
    await user.click(screen.getByRole("combobox", { name: "Quick filters" }));
    await user.click(screen.getByRole("option", { name: "Errors" }));
    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Quick filters" }),
      ).toHaveTextContent("Errors"),
    );
    await user.click(screen.getByRole("combobox", { name: "Time range" }));
    await user.click(screen.getByRole("option", { name: "Last 24 hours" }));
    await waitFor(() =>
      expect(
        new URLSearchParams(window.location.search).get("started_after"),
      ).toBeTruthy(),
    );
  });
});

describe("Logs card keyboard navigation", () => {
  it("moves focus from the skip link to the first request card", async () => {
    const user = userEvent.setup();
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      matches: query === CARD_QUERY,
      media: query,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    try {
      render(<Page />);
      const list = await screen.findByRole("list", { name: "Requests" });
      const card = within(list).getByRole("button", { name: /gpt-4o/ });
      await user.tab();
      expect(
        screen.getByRole("link", { name: "Skip to the request list" }),
      ).toHaveFocus();
      await user.keyboard("{Enter}");
      expect(card).toHaveFocus();
    } finally {
      vi.restoreAllMocks();
    }
  });
});

describe("Logs tools on a phone", () => {
  beforeEach(() => {
    enqueueSnackbar.mockClear();
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      matches: query === CARD_QUERY,
      media: query,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it.each([
    { ordering: "latency_ms", label: "Fastest first" },
    { ordering: "cost", label: "Least expensive first" },
    { ordering: "total_tokens", label: "Fewest tokens first" },
    { ordering: "status_code", label: "Status, low to high" },
  ])(
    "selects $label in a shared view and can switch to newest first",
    async ({ ordering, label }) => {
      const user = userEvent.setup();
      const older = {
        ...ROW,
        id: "older",
        model: "older-model",
        started_at: "2026-05-20T12:00:00Z",
      };
      axiosInstance.get.mockImplementation(async (url, options) => {
        if (url === "/volume") return { data: { result: { series: [] } } };
        const results =
          options?.params?.ordering === ordering ? [older, ROW] : [ROW, older];
        return { data: { result: { results, count: 50 } } };
      });
      window.history.pushState(
        {},
        "",
        `/dashboard/gateway/logs?sort=${ordering}&provider=openai&page=2`,
      );
      render(<Page />);
      const list = await screen.findByRole("list", { name: "Requests" });
      const firstCard = () => within(list).getAllByRole("button")[0];
      expect(firstCard()).toHaveAccessibleName(/older-model/);
      const picker = screen.getByRole("combobox", { name: /^Sort by\b/ });
      expect(picker).toHaveTextContent(label);
      await user.click(picker);
      expect(screen.getByRole("option", { name: label })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      await user.click(screen.getByRole("option", { name: "Newest first" }));
      const params = () =>
        Object.fromEntries(new URLSearchParams(window.location.search));
      expect(params()).toEqual({
        sort: "-started_at",
        provider: "openai",
        page: "1",
      });
      await waitFor(() => expect(firstCard()).toHaveAccessibleName(/gpt-4o/));
      expect(picker).toHaveTextContent("Newest first");
      await user.click(picker);
      await user.click(screen.getByRole("option", { name: label }));
      expect(params().sort).toBe(ordering);
      await waitFor(() =>
        expect(firstCard()).toHaveAccessibleName(/older-model/),
      );
    },
  );

  it.each([
    { result: "success", message: "View link copied" },
    {
      result: "denial",
      message: "Could not copy the link. Copy the address from your browser.",
    },
  ])(
    "shows clipboard $result in the page instead of over the heading",
    async ({ result, message }) => {
      const user = userEvent.setup();
      const clipboard = vi.spyOn(navigator.clipboard, "writeText");
      if (result === "success") clipboard.mockResolvedValue();
      else clipboard.mockRejectedValue(new Error("Clipboard denied"));
      const view = "/dashboard/gateway/logs?model=gpt-4o&sort=latency_ms";
      window.history.pushState({}, "", view);
      render(<Page />);
      await screen.findByRole("list", { name: "Requests" });
      const copy = screen.getByRole("button", { name: "Copy view link" });
      await user.click(copy);
      const feedback = await screen.findByText(message);
      expect(feedback).toHaveAttribute("role", "status");
      expect(feedback).toBeVisible();
      expect(
        screen.getByRole("heading", { name: "Request logs" }),
      ).toBeVisible();
      expect(copy).toHaveFocus();
      expect(clipboard).toHaveBeenCalledWith(
        `${window.location.origin}${view}`,
      );
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it("keeps the latest copy feedback when an earlier write finishes late", async () => {
    const user = userEvent.setup();
    let rejectEarlierWrite;
    const earlierWrite = new Promise((_, reject) => {
      rejectEarlierWrite = reject;
    });
    const clipboard = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockReturnValueOnce(earlierWrite)
      .mockResolvedValueOnce();
    render(<Page />);
    await screen.findByRole("list", { name: "Requests" });
    const copy = screen.getByRole("button", { name: "Copy view link" });
    await user.click(copy);
    await user.click(screen.getByRole("combobox", { name: "Quick filters" }));
    await user.click(screen.getByRole("option", { name: "Errors" }));
    await user.click(copy);
    expect(clipboard).toHaveBeenCalledTimes(2);
    expect(clipboard.mock.calls[1][0]).not.toBe(clipboard.mock.calls[0][0]);
    const feedback = await screen.findByText("View link copied");

    await act(async () => {
      rejectEarlierWrite(new Error("Clipboard denied"));
    });
    expect(feedback).toHaveTextContent("View link copied");
  });

  it.each(["fixed range", "open range"])(
    "recovers both failed reads for a %s with one retry",
    async (range) => {
      const user = userEvent.setup();
      vi.useFakeTimers({ toFake: ["Date"] });
      const now = Date.parse("2026-05-21T12:00:00Z");
      vi.setSystemTime(now);
      const params = new URLSearchParams({
        started_after: "2026-05-21T00:00:00Z",
      });
      if (range === "fixed range")
        params.set("started_before", "2026-05-21T12:00:00Z");
      window.history.pushState({}, "", `/dashboard/gateway/logs?${params}`);
      let phase = "loaded";
      axiosInstance.get.mockImplementation(async (url) => {
        if (phase === "failed") throw new Error("Read failed");
        if (url === "/volume") {
          const series = [
            {
              bucket: "2026-05-21T10:00:00Z",
              request_count: phase === "recovered" ? 5 : 2,
              error_count: 1,
            },
          ];
          return { data: { result: { series } } };
        }
        const row =
          phase === "recovered" ? { ...ROW, model: "fresh-model" } : ROW;
        return { data: { result: { results: [row], count: 1 } } };
      });
      render(<Page />);
      const list = await screen.findByRole("list", { name: "Requests" });
      await screen.findByRole("img", { name: /2 requests, 1 errors/ });
      phase = "failed";
      vi.setSystemTime(now + 1000);
      await user.click(screen.getByRole("button", { name: "Refresh" }));
      const logsAlert = (
        await screen.findByText(/Request logs could not be refreshed/)
      ).closest('[role="alert"]');
      await screen.findByText(/Request volume could not be refreshed/);
      expect(
        within(list).getByRole("button", { name: /gpt-4o/ }),
      ).toBeVisible();
      expect(
        screen.getByRole("img", { name: /2 requests, 1 errors/ }),
      ).toBeVisible();

      phase = "recovered";
      // The logs notice's one retry refreshes both reads.
      await user.click(
        within(logsAlert).getByRole("button", { name: "Try again" }),
      );
      await within(list).findByRole("button", { name: /fresh-model/ });
      expect(
        await screen.findByRole("img", { name: /5 requests, 1 errors/ }),
      ).toBeVisible();
      expect(
        screen.queryByText(/could not be refreshed/),
      ).not.toBeInTheDocument();
    },
  );
});
