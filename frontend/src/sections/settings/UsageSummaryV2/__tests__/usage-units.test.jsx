import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render, screen } from "src/utils/test-utils";

import UsageChart from "../UsageChart";
import WorkspaceBreakdown from "../WorkspaceBreakdown";
import { formatTierRange, formatUsageUnit } from "../usage-units";

const state = vi.hoisted(() => ({ get: vi.fn(), chart: null }));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => state.get(...args) },
  endpoints: {
    settings: {
      v2: {
        usageTimeSeries: "/usage/v2/usage-time-series/",
        usageWorkspaceBreakdown: "/usage/v2/usage-workspace-breakdown/",
      },
    },
  },
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    state.chart = props;
    return null;
  },
}));

function renderWithQuery(ui) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("formatUsageUnit", () => {
  // Every unit in the price list, plus "credit" and "unit" from the overview.
  it.each([
    ["vcpu_hour", "vCPU hour", "vCPU hours"],
    ["gib_hour", "GiB hour", "GiB hours"],
    ["gpu_hour", "GPU hour", "GPU hours"],
    ["cu_hour", "CU hour", "CU hours"],
    ["gb_month", "GB-month", "GB-months"],
    ["gb", "GB", "GB"],
    ["usd", "USD", "USD"],
    ["call", "call", "calls"],
    ["check", "check", "checks"],
    ["command", "command", "commands"],
    ["credit", "credit", "credits"],
    ["event", "event", "events"],
    ["hit", "hit", "hits"],
    ["minute", "minute", "minutes"],
    ["request", "request", "requests"],
    ["run", "run", "runs"],
    ["token", "token", "tokens"],
    ["trace", "trace", "traces"],
    ["unit", "unit", "units"],
  ])("names %s", (unit, singular, plural) => {
    expect(formatUsageUnit(unit, 1)).toBe(singular);
    expect(formatUsageUnit(unit, 0)).toBe(plural);
    expect(formatUsageUnit(unit, 2.5)).toBe(plural);
    expect(formatUsageUnit(unit)).toBe(plural);
  });

  it("keeps the units that already read well", () => {
    expect(formatUsageUnit("events", 5)).toBe("events");
    expect(formatUsageUnit("events", 1)).toBe("event");
    expect(formatUsageUnit("GB", 1)).toBe("GB");
    expect(formatUsageUnit("USD")).toBe("USD");
  });

  it("shows an unknown unit with spaces and a missing one as nothing", () => {
    expect(formatUsageUnit("tb_day", 2)).toBe("tb day");
    expect(formatUsageUnit(undefined, 2)).toBe("");
  });
});

describe("formatTierRange", () => {
  it.each([
    ["First 10 vcpu_hour (included)", "First 10 vCPU hours (included)"],
    ["First 1 gb_month (included)", "First 1 GB-month (included)"],
    ["First 0.25 gb_month (included)", "First 0.25 GB-months (included)"],
    ["1024 to 10240 gb", "1024 to 10240 GB"],
    ["Above 1000000 run", "Above 1000000 runs"],
    ["All usage (hit)", "All usage (hits)"],
    ["Full trace and eval index (gb)", "Full trace and eval index (GB)"],
    ["Off (zero data retention) (gb)", "Off (zero data retention) (GB)"],
    ["0 to 10,000 events", "0 to 10,000 events"],
    ["Above 10K events", "Above 10K events"],
  ])("turns %s into %s", (range, expected) => {
    expect(formatTierRange(range)).toBe(expected);
  });

  it("shows nothing for a missing range", () => {
    expect(formatTierRange(undefined)).toBe("");
  });
});

describe("units in the usage details", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    state.chart = null;
  });

  it("names the unit in the chart tooltip and the free tier line", async () => {
    state.get.mockResolvedValue({
      data: { result: { series: [{ date: "2026-12-01", usage: 3 }] } },
    });
    renderWithQuery(
      <UsageChart
        dimension="sandbox_vcpu_hours"
        period="2026-12"
        freeAllowance={10}
        displayUnit="vcpu_hour"
      />,
    );

    expect(
      await screen.findByText("Free tier (10 vCPU hours)"),
    ).toBeInTheDocument();
    const { formatter } = state.chart.options.tooltip.y;
    expect(formatter(3)).toBe("3 vCPU hours");
    expect(formatter(1)).toBe("1 vCPU hour");
  });

  it("names the unit in the workspace table header", async () => {
    state.get.mockResolvedValue({
      data: {
        result: {
          workspaces: [
            { workspace_id: "ws-1", workspace_name: "Research", usage: 3 },
          ],
        },
      },
    });
    renderWithQuery(
      <WorkspaceBreakdown
        dimension="kept_files_gb_month"
        period="2026-12"
        displayUnit="gb_month"
      />,
    );

    expect(await screen.findByText("Usage (GB-months)")).toBeInTheDocument();
  });
});
