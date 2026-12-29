import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import OverviewTab from "../OverviewTab";

const { mockOverview } = vi.hoisted(() => ({
  mockOverview: vi.fn(),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: (...args) => mockOverview(...args),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("src/api/shared-links", () => ({
  useSharedIssueTrace: () => ({ data: undefined, isLoading: false }),
}));

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

vi.mock("apexcharts", () => ({
  default: vi.fn().mockImplementation(() => ({
    render: vi.fn(),
    destroy: vi.fn(),
    updateOptions: vi.fn(),
    updateSeries: vi.fn(),
  })),
}));

const ERROR = {
  cluster_id: "cluster-users",
  project_id: "proj-1",
  source: "scanner",
  users_affected: 7,
};

function renderWith(overview) {
  mockOverview.mockReturnValue({ data: overview, isLoading: false });
  render(<OverviewTab _error={ERROR} />);
}

function usersHeaderTotal() {
  const label = screen.getByText("Users");
  return label.parentElement.nextElementSibling.textContent;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("OverviewTab Events/Users header", () => {
  it("shows the API's distinct window total, not the sum of daily users", () => {
    renderWith({
      representative_total: 5,
      representative_traces: [],
      users_in_window: 2,
      events_over_time: [
        { date: "2026-12-22", errors: 3, passing: 0, users: 2 },
        { date: "2026-12-23", errors: 2, passing: 0, users: 1 },
      ],
    });

    expect(usersHeaderTotal()).toBe("2");
  });

  it("shows 0 when the API reports no users, without estimating", () => {
    renderWith({
      representative_total: 5,
      representative_traces: [],
      users_in_window: 0,
      events_over_time: [
        { date: "2026-12-22", errors: 3, passing: 0 },
        { date: "2026-12-23", errors: 2, passing: 0 },
      ],
    });

    expect(usersHeaderTotal()).toBe("0");
  });
});
