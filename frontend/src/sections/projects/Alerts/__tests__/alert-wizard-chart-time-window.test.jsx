import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";
import AlertConfiguration from "../components/AlertConfiguration";
// Loaded up front, so the drawer's lazily loaded form mounts without a wait.
import "../components/AlertSettingsForm";
import { resetAlertStoreState, useAlertStore } from "../store/useAlertStore";
import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";

// The create wizard's preview chart spans the selected time window. The
// preview returns only the buckets that hold data; with one bucket the chart
// fitted its axis around that point and ran it days past today with 7D
// selected (OME-146 alerts-wizard step 2).

// The graph was read at 12:00:20 UTC on 29 Nov, so the read minute ends at
// 12:01.
const READ_AT = Date.UTC(2026, 10, 29, 12, 0, 20);
const READ_MINUTE_END = Date.UTC(2026, 10, 29, 12, 1, 0);
const ONE_BUCKET = {
  result: [{ timestamp: "2026-11-29T05:00:00", value: 50 }],
};

// A preset range sends offset-less text, which the server reads as UTC.
const SEVEN_DAYS = {
  dateFilter: ["2026-11-22 12:00:20", "2026-11-29 23:59:59"],
  dateOption: "7D",
};
// A custom range sends instants with a Z.
const PAST_DAYS = {
  dateFilter: ["2026-11-20T00:00:00.000Z", "2026-11-23T00:00:00.000Z"],
  dateOption: "Custom",
};
const PAST_BUCKET = {
  result: [{ timestamp: "2026-11-21T08:00:00", value: 50 }],
};

const mocks = vi.hoisted(() => ({ chart: vi.fn(() => null) }));

vi.mock("../components/AlertsChart", async (importOriginal) => ({
  ...(await importOriginal()),
  default: mocks.chart,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "src/sections/projects/LLMTracing/TracingControls",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);

for (const name of [
  "solar:alt-arrow-up-linear",
  "solar:close-linear",
  "solar:add-linear",
]) {
  registerOfflineIcon(name, bundled[name]);
}

let queryClient;

const lastChart = () => mocks.chart.mock.calls.at(-1)?.[0];
const line = () => lastChart()?.series?.at(-1)?.data ?? [];

const openCreateWizard = ({ dateFilter, graph }) => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(READ_AT);
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  vi.spyOn(axios, "post").mockResolvedValue({ data: graph });
  useAlertStore.setState({
    openSheetView: null,
    openCreateAlerts: true,
    selectedProject: "project-new",
    alertType: "span_response_time",
    mainPage: false,
  });
  useAlertSheetStore.setState({
    alertRuleDetails: null,
    gridRef: { current: null },
  });
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  renderWithRouter(
    <QueryClientProvider client={queryClient}>
      <SnackbarProvider>
        <AlertConfiguration dateFilter={dateFilter} setDateFilter={vi.fn()} />
      </SnackbarProvider>
    </QueryClientProvider>,
  );
};

describe("the create wizard's preview chart time axis", () => {
  beforeEach(() => {
    resetAlertStoreState();
    resetAlertSheetStoreState();
    mocks.chart.mockClear();
  });

  afterEach(() => {
    cleanup();
    queryClient?.clear();
    vi.useRealTimers();
    vi.restoreAllMocks();
    resetAlertStoreState();
    resetAlertSheetStoreState();
  });

  it("runs from the start of the 7D window to the read time, not past today", async () => {
    openCreateWizard({ dateFilter: SEVEN_DAYS, graph: ONE_BUCKET });

    await waitFor(() => expect(line()).toHaveLength(1), { timeout: 5000 });
    const { xaxis } = lastChart().options;
    expect(xaxis.type).toBe("datetime");
    expect(xaxis.min).toBe(Date.parse("2026-11-22T12:00:20Z"));
    expect(xaxis.max).toBe(READ_MINUTE_END);
    expect(xaxis.max).toBeGreaterThanOrEqual(line()[0].x);
    expect(xaxis.labels?.datetimeUTC).toBe(false);
  });

  it("spans a past custom range end to end", async () => {
    openCreateWizard({ dateFilter: PAST_DAYS, graph: PAST_BUCKET });

    await waitFor(() => expect(line()).toHaveLength(1), { timeout: 5000 });
    const { xaxis } = lastChart().options;
    expect(xaxis.min).toBe(Date.parse("2026-11-20T00:00:00Z"));
    expect(xaxis.max).toBe(Date.parse("2026-11-23T00:00:00Z"));
  });
});
