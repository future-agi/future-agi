import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import OverviewTab from "../OverviewTab";

const h = vi.hoisted(() => ({ charts: [], overview: null }));

vi.mock("apexcharts", () => ({
  default: class {
    constructor(_el, options) {
      h.charts.push(options);
    }
    render() {}
    destroy() {}
  },
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/api/shared-links", () => ({
  useSharedIssueTrace: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedOverview: () => ({ data: h.overview, isLoading: false }),
}));

// An overview read without user counts: `users` is 0 on every day and
// `users_in_window` is absent. OverviewTab.eventsUsers covers reads with them.
const day = (date, errors) => ({ date, errors, passing: 0, users: 0 });
const issue = { cluster_id: "E-1", users_affected: 13, trace_count: 61 };

const renderOverview = (days) => {
  h.overview = {
    events_over_time: days,
    pattern_summary: { insights: [], key_moments: [] },
    representative_traces: [],
    representative_total: 61,
  };
  return render(<OverviewTab _error={issue} />);
};

describe("Error Feed Overview: events over time", () => {
  beforeEach(() => {
    h.charts.length = 0;
  });

  it("draws the events alone, without a count of users the days do not have", () => {
    renderOverview([day("2026-12-23", 50), day("2026-12-24", 61)]);

    expect(screen.getByText("Events")).toBeInTheDocument();
    expect(screen.getByText("111")).toBeInTheDocument();
    expect(screen.queryByText("Users")).not.toBeInTheDocument();
    expect(h.charts).toHaveLength(1);
    expect(h.charts[0].series.map((s) => s.name)).toEqual(["Events"]);
    expect(h.charts[0].series[0].data.map((p) => p.y)).toEqual([50, 61]);
  });

  it("dates the totals of a quiet issue as all time", () => {
    renderOverview([day("2026-12-24", 2)]);

    expect(screen.getByText("All time")).toBeInTheDocument();
    expect(screen.getByText("61 traces · 13 users")).toBeInTheDocument();
    expect(screen.queryByText("Last 7 days")).not.toBeInTheDocument();
  });

  it("puts the traces above the trace on a phone, beside it from 900 px", () => {
    renderOverview([day("2026-12-24", 61)]);

    const list = screen.getByTestId("issue-traces");
    const both = rulesOf(list.parentElement);
    expect(both.base["flex-direction"]).toBe("column");
    expect(both[MD_UP]["flex-direction"]).toBe("row");
    const rules = rulesOf(list);
    expect(rules.base.width).toBe("100%");
    expect(rules[MD_UP].width).toBe("276px");
    expect(rules[MD_UP]["max-height"]).toBe("none");
    const handle = rulesOf(list.nextElementSibling);
    expect(handle.base.display).toBe("none");
    expect(handle[MD_UP].display).toBe("block");
  });
});
