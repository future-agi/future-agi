/* global process */
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { render as renderWithProviders } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));

vi.mock("src/api/errorFeed/epochFromIssue", async (importOriginal) => ({
  ...(await importOriginal()),
  useIssueEpochs: () => ({ jobs: {} }),
}));

vi.mock("src/utils/telemetry", () => ({
  startActionTimer: vi.fn(),
  ERROR_FEED_DETAIL_TIMER: "detail",
  ERROR_FEED_TAB_TIMER: "tab",
}));

import ErrorFeedTable from "../components/ErrorFeedTable";
import ErrorTrendSparkline from "../components/ErrorTrendSparkline";
import {
  DEFAULT_TIME_RANGE,
  useErrorFeedApiParams,
  useErrorFeedStore,
} from "../store";

function renderTable(props = {}) {
  return render(
    <MemoryRouter>
      <ErrorFeedTable
        rows={[]}
        total={0}
        isLoading={false}
        selected={[]}
        onSelect={vi.fn()}
        onSelectAll={vi.fn()}
        onRowAction={vi.fn()}
        {...props}
      />
    </MemoryRouter>,
  );
}

describe("Error Feed table and store semantics", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    act(() => {
      useErrorFeedStore.setState({
        searchQuery: "",
        selectedProject: "",
        selectedEnvironment: "",
        selectedStatus: "",
        selectedSeverity: "",
        selectedErrorType: "",
        selectedFixLayer: "",
        selectedSource: "",
        timeRange: DEFAULT_TIME_RANGE,
        page: 0,
      });
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("defaults to 30 days and omits time_range_days for All time", () => {
    expect(DEFAULT_TIME_RANGE).toBe("30");
    const { result } = renderHook(() => useErrorFeedApiParams());
    expect(result.current.time_range_days).toBe(30);

    act(() => {
      useErrorFeedStore.getState().setTimeRange("");
    });
    expect(result.current.time_range_days).toBeUndefined();
  });

  it("names the active time window in the empty state instead of saying everything looks good", () => {
    renderTable({ rows: [], total: 0 });
    expect(
      screen.getByText("No errors found in the last 30 days"),
    ).toBeTruthy();
    expect(
      screen.queryByText("No errors — everything looks good!"),
    ).toBeNull();
  });

  it("shows Calls header and dash for unreported voice users, and passes project_id on row click", () => {
    const voiceRow = {
      cluster_id: "S-VOICE01",
      project_id: "proj-voice-1",
      project: "Voice Project",
      modality: "voice",
      error: { name: "Call dropped", type: "ToolError" },
      source: "scanner",
      severity: "high",
      status: "for_review",
      trace_count: 12,
      users_affected: 0,
      trends: [],
      events_7d: 0,
      last_seen: new Date().toISOString(),
    };

    renderTable({ rows: [voiceRow], total: 1 });

    expect(screen.getByText("Calls")).toBeTruthy();
    expect(screen.getByLabelText("Not reported by this provider")).toBeTruthy();

    fireEvent.click(screen.getByText("Call dropped"));
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/error-feed/S-VOICE01?project_id=proj-voice-1",
    );
  });

  it("derives the header checkbox from the visible rows' ids, not the selection size", () => {
    const row = (id) => ({
      cluster_id: id,
      project_id: "p-1",
      project: "Project",
      error: { name: `Issue ${id}`, type: "ToolError" },
      source: "scanner",
      severity: "high",
      status: "for_review",
      trace_count: 1,
      users_affected: 1,
      trends: [],
      last_seen: new Date().toISOString(),
    });
    const rows = [row("v-1"), row("v-2"), row("v-3")];
    const header = () => screen.getAllByRole("checkbox")[0];

    const { rerender } = renderTable({
      rows,
      total: 3,
      canTriage: true,
      selected: ["x-1", "x-2", "x-3"],
    });
    expect(header().checked).toBe(false);
    expect(header().getAttribute("data-indeterminate")).toBe("false");

    const rerenderWith = (selected) =>
      rerender(
        <MemoryRouter>
          <ErrorFeedTable
            rows={rows}
            total={3}
            isLoading={false}
            canTriage
            selected={selected}
            onSelect={vi.fn()}
            onSelectAll={vi.fn()}
          />
        </MemoryRouter>,
      );

    rerenderWith(["x-1", "v-1"]);
    expect(header().checked).toBe(false);
    expect(header().getAttribute("data-indeterminate")).toBe("true");

    rerenderWith(["v-1", "v-2", "v-3"]);
    expect(header().checked).toBe(true);
    expect(header().getAttribute("data-indeterminate")).toBe("false");
  });

  it("renders root_cause_preview on line 2 when present and falls back to tags when null", () => {
    const baseRow = {
      cluster_id: "S-RCA01",
      project_id: "proj-1",
      project: "Support Bot",
      modality: "text",
      error: { name: "Upstream request failed", type: "ToolFailureError" },
      source: "scanner",
      severity: "high",
      status: "for_review",
      trace_count: 5,
      users_affected: 2,
      trends: [],
      events_7d: 0,
      last_seen: new Date().toISOString(),
    };

    const { unmount } = renderTable({
      rows: [{ ...baseRow, root_cause_preview: "Upstream times out." }],
      total: 1,
    });
    expect(screen.getByText("Upstream times out.")).toBeTruthy();
    expect(screen.queryByText("Tool Failure")).toBeNull();
    expect(screen.queryByText("Scanner")).toBeNull();
    unmount();

    renderTable({
      rows: [{ ...baseRow, root_cause_preview: null }],
      total: 1,
    });
    expect(screen.queryByText("Upstream times out.")).toBeNull();
    expect(screen.getByText("Tool Failure")).toBeTruthy();
    expect(screen.getByText("Scanner")).toBeTruthy();
  });

  it("names its count of traces Traces, and the week's events the week's", () => {
    const midnight = new Date();
    // The server sends each day as its midnight in UTC.
    midnight.setUTCHours(0, 0, 0, 0);
    // One trace can hold several events (FeedListRowSerializer).
    const row = {
      cluster_id: "E-3BE077",
      project_id: "proj-1",
      project: "Text Project",
      modality: "text",
      error: { name: "clk_words failed", type: "eval" },
      source: "eval",
      severity: "medium",
      status: "for_review",
      occurrences: 111,
      trace_count: 61,
      users_affected: 13,
      trends: [{ timestamp: midnight.toISOString(), value: 7, users: 0 }],
      last_seen: new Date().toISOString(),
    };

    // The week's line is drawn in the theme's colours.
    renderWithProviders(
      <ErrorFeedTable
        rows={[row]}
        total={1}
        isLoading={false}
        selected={[]}
        onSelect={vi.fn()}
        onSelectAll={vi.fn()}
        onRowAction={vi.fn()}
      />,
    );

    expect(screen.getByText("Traces")).toBeTruthy();
    expect(screen.queryByText("Events")).toBeNull();
    expect(screen.getByText("61")).toBeTruthy();
    expect(screen.getByLabelText("7 events in last 7d")).toBeTruthy();
  });

  it("totals the activity sparkline from events_7d, not the lifetime trace_count", () => {
    const row = {
      cluster_id: "S-ACT01",
      project_id: "proj-1",
      project: "Support Bot",
      modality: "text",
      error: { name: "Upstream request failed", type: "ToolFailureError" },
      source: "scanner",
      severity: "high",
      status: "for_review",
      trace_count: 50,
      users_affected: 2,
      events_7d: 2,
      trends: [
        "2026-12-18",
        "2026-12-19",
        "2026-12-20",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
      ].map((day, i) => ({
        timestamp: `${day}T00:00:00Z`,
        value: i === 6 ? 2 : 0,
      })),
      last_seen: new Date().toISOString(),
    };

    renderWithProviders(
      <ErrorFeedTable
        rows={[row]}
        total={1}
        isLoading={false}
        selected={[]}
        onSelect={vi.fn()}
        onSelectAll={vi.fn()}
        onRowAction={vi.fn()}
      />,
    );

    expect(screen.getByLabelText("2 events in last 7d")).toBeTruthy();
    expect(screen.queryByLabelText("50 events in last 7d")).toBeNull();
  });

  it("keeps the oldest of the seven days for a viewer west of UTC", () => {
    const previousZone = process.env.TZ;
    process.env.TZ = "America/New_York";
    try {
      // Without the zone the test passes whatever the code does.
      expect(new Date("2026-12-19T00:00:00Z").getDate()).toBe(18);
      vi.useFakeTimers({ toFake: ["Date"] });
      vi.setSystemTime(new Date("2026-12-25T15:00:00Z"));
      const { container } = renderWithProviders(
        <ErrorTrendSparkline
          data={[{ timestamp: "2026-12-19T00:00:00Z", value: 7, users: 0 }]}
        />,
      );
      const week = screen.getByLabelText("7 events in last 7d");
      // The first of the seven days is named by the server's date.
      fireEvent.mouseEnter(container.querySelector("rect"));
      expect(week.getAttribute("aria-label")).toBe("Dec 19 (UTC): 7 events");
    } finally {
      vi.useRealTimers();
      // Assigning undefined would set the zone to the string "undefined".
      if (previousZone === undefined) delete process.env.TZ;
      else process.env.TZ = previousZone;
    }
  });

});
