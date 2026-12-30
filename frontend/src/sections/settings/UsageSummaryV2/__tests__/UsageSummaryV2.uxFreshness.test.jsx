import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mockGet = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mockGet(...args),
    post: vi.fn(),
  },
  endpoints: {
    settings: {
      v2: {
        usageOverview: "/usage/v2/usage-overview/",
        usageHistory: "/usage/v2/usage-history/",
        usageBreakdown: "/usage/v2/usage-breakdown/",
        notifications: "/usage/v2/notifications/",
      },
    },
  },
}));

vi.mock("src/utils/format-number", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    fCurrency: (val) => `$${Number(val || 0).toFixed(2)}`,
  };
});

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({
    user: { organization_role: "Owner" },
  }),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, enqueueSnackbar: vi.fn() };
});

vi.mock("../UsageChart", () => ({
  default: () => <div data-testid="usage-chart" />,
}));

vi.mock("../WorkspaceBreakdown", () => ({
  default: () => <div data-testid="workspace-breakdown" />,
}));

vi.mock("../SimulationRunLimitCard", () => ({
  default: () => <div data-testid="simulation-run-limit-card" />,
  runPolicyKey: ["v2-run-policy"],
}));

function buildOverview() {
  const futureEnd = new Date(Date.now() + 10 * 24 * 60 * 60 * 1000)
    .toISOString()
    .slice(0, 10);
  const start = new Date().toISOString().slice(0, 10);
  return {
    data: {
      result: {
        plan: "payg",
        plan_display_name: "Team",
        period: start.slice(0, 7),
        billing_period_start: start,
        billing_period_end: futureEnd,
        total_estimated_cost: 12.5,
        dimensions: [
          {
            key: "ai_gateway_requests",
            display_name: "AI Gateway Requests (Included)",
            display_unit: "request",
            current_usage: 166,
            current_usage_raw: 166,
            projected_usage: 210,
            free_allowance: 0,
            is_included: true,
            estimated_cost: 0,
            tier_breakdown: [],
          },
          {
            key: "ai_credits",
            display_name: "AI Credits",
            display_unit: "credit",
            current_usage: 250,
            current_usage_raw: 250,
            projected_usage: 400,
            free_allowance: 1000,
            estimated_cost: 0,
            tier_breakdown: [],
          },
          {
            key: "gpu_hours",
            display_name: "GPU Hours",
            display_unit: "gpu_hour",
            current_usage: 12,
            current_usage_raw: 12,
            projected_usage: 12,
            free_allowance: 0,
            is_included: false,
            estimated_cost: 24,
            tier_breakdown: [],
          },
          {
            // Another meter used up the allowance that they share.
            key: "deployment_vcpu_hours",
            display_name: "Deployment Compute",
            display_unit: "vcpu_hour",
            current_usage: 5,
            current_usage_raw: 5,
            projected_usage: 5,
            free_allowance: 10,
            is_included: false,
            estimated_cost: 0.15,
            tier_breakdown: [
              { range: "0+", usage: 5, rate: "$0.03/vCPU-hour", cost: 0.15 },
            ],
          },
        ],
      },
    },
  };
}

describe("UsageSummaryV2 freshness, gauges, and redundant metric card fixes", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGet.mockImplementation((url) => {
      if (url === "/usage/v2/usage-overview/") {
        return Promise.resolve(buildOverview());
      }
      if (url === "/usage/v2/notifications/") {
        return Promise.resolve({ data: { result: { banners: [] } } });
      }
      return Promise.resolve({ data: { result: {} } });
    });
  });

  it("drives Updated label from dataUpdatedAt silently, omits fake gauge on unlimited meters, and drops duplicate Days remaining card", async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <UsageSummaryV2 />
      </QueryClientProvider>,
    );

    // P1-1: Initial dataUpdatedAt populates "Updated just now" without live-region spam
    const updatedLabel = await screen.findByText("Updated just now");
    expect(updatedLabel).toHaveAttribute("aria-live", "off");
    expect(updatedLabel.closest('[role="status"]')).toBeNull();

    // P1-2: Unlimited/included meter renders count + "No limit" and NO progress bar,
    // while limited meter (AI Credits) renders a single usage gauge.
    expect(
      screen.getByRole("heading", { name: "AI Gateway Requests (Included)" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/No limit/)).toBeInTheDocument();
    expect(screen.getAllByTestId("usage-gauge")).toHaveLength(1);

    // P1-3: Header chip shows days left, and redundant "Days remaining" KPI card is gone
    expect(screen.getByText(/days left/)).toBeInTheDocument();
    expect(screen.queryByText("Days remaining")).toBeNull();

    // Triggering a background refetch updates dataUpdatedAt silently (aria-live remains off)
    await queryClient.refetchQueries({ queryKey: ["v2-usage-overview"] });
    await waitFor(() => {
      expect(screen.getByText("Updated just now")).toHaveAttribute(
        "aria-live",
        "off",
      );
    });
  });

  const show = async () => {
    const { default: UsageSummaryV2 } = await import("../UsageSummaryV2");
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <UsageSummaryV2 />
      </QueryClientProvider>,
    );
    await screen.findByText("Updated just now");
  };

  it("never says that paid usage has no limit", async () => {
    await show();
    // The included meter alone.
    expect(screen.getAllByText(/No limit/)).toHaveLength(1);
    expect(screen.getByText(/No limit/)).toHaveTextContent(/^166/);
    expect(screen.getByText(/No free allowance/)).toHaveTextContent(/^12/);
    expect(screen.getByText(/Free allowance used up/)).toHaveTextContent(/^5/);
    // Only the meter with a free part left says how much of it is used.
    expect(screen.getAllByText(/of free tier used/)).toHaveLength(1);
  });

  it("tells a screen reader of a refresh by hand, not of the first load", async () => {
    await show();
    const status = screen
      .getAllByRole("status")
      .find((one) => one.textContent === "");
    expect(status).toBeDefined();
    expect(screen.queryByText("Usage data updated")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Refresh usage data" }));
    await waitFor(() => expect(status).toHaveTextContent("Usage data updated"));
  });
});
