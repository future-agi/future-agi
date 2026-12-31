import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "src/utils/test-utils";
import type { RunCostDetailApi } from "src/generated/api-contracts/api.schemas";
import RunCostDrawer from "../RunCostDrawer";

function renderDrawer(
  detail: RunCostDetailApi | null,
  overrides: Partial<Parameters<typeof RunCostDrawer>[0]> = {},
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <RunCostDrawer
        open
        onClose={vi.fn()}
        executionId="exec-1"
        runLabel="Run 2"
        summary={detail}
        detailOverride={detail}
        {...overrides}
      />
    </QueryClientProvider>,
  );
}

const FINAL_DETAIL: NonNullable<RunCostDetailApi> = {
  credits: 965,
  basis: "list_rate",
  state: "final",
  max_credits: 1000,
  limit_reached_at: "2026-12-02T00:11:00Z",
  stopped_by: "run_limit",
  not_started: 18,
  final_credits: 965,
  cost_final_at: "2026-12-02T00:11:00Z",
  cost_adjusted_at: null,
  late_usage_credits: null,
  reason: null,
  by_action: [
    {
      action: "simulation",
      quantity: 1_063_600,
      unit: "tokens",
      rate_credits: 0.0004,
      credits: 425,
    },
    {
      action: "evaluations",
      quantity: null,
      unit: null,
      rate_credits: null,
      credits: 540,
    },
  ],
  not_in_total: [
    { item: "not_started", count: 18 },
    { item: "platform_failure", count: 2 },
  ],
  uncounted: ["error_localizer", "eval_only_reruns"],
};

describe("RunCostDrawer", () => {
  it("renders final cost with two by-action rows summing to credits, not-in-total, and uncounted items", () => {
    renderDrawer(FINAL_DETAIL);

    expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
      "965 credits",
    );
    expect(screen.getByTestId("run-cost-drawer-meta")).toHaveTextContent(
      "Final · Run limit 1,000 credits · reached · standard rates",
    );
    // Run cost copy must not promise list rates or a monthly free tier.
    expect(document.body).not.toHaveTextContent(/list rates/i);
    expect(document.body).not.toHaveTextContent(/monthly free tier/i);

    const simRow = screen.getByTestId("run-cost-action-simulation");
    expect(simRow).toHaveTextContent("Simulation");
    expect(simRow).toHaveTextContent("44%");
    expect(simRow).toHaveTextContent("1.06M tokens");
    expect(simRow).toHaveTextContent("400 / 1M tokens");
    expect(simRow).toHaveTextContent("425");

    const evalRow = screen.getByTestId("run-cost-action-evaluations");
    expect(evalRow).toHaveTextContent("Evaluations");
    expect(evalRow).toHaveTextContent("56%");
    expect(evalRow).toHaveTextContent("540");

    expect(screen.getByTestId("run-cost-by-action-total")).toHaveTextContent(
      "965",
    );

    expect(
      screen.getByTestId("run-cost-excluded-not_started"),
    ).toHaveTextContent(/18 calls · limit reached · not charged/);
    expect(
      screen.getByTestId("run-cost-excluded-platform_failure"),
    ).toHaveTextContent(/2 calls · aren't charged/);

    const uncounted = screen.getByTestId("run-cost-uncounted");
    expect(uncounted).toHaveTextContent("Error localizer");
    expect(uncounted).toHaveTextContent("Evaluation-only reruns and Add evals");
    expect(uncounted.textContent).not.toContain("error_localizer");
    expect(uncounted.textContent).not.toContain("eval_only_reruns");

    expect(screen.queryByTestId("run-cost-adjustments")).toBeNull();
  });

  it("renders running and provisional states honestly (never labelled final)", () => {
    const { rerender } = renderDrawer({
      ...FINAL_DETAIL,
      state: "running",
      cost_final_at: null,
      final_credits: null,
    });
    expect(screen.getByTestId("run-cost-drawer-meta")).toHaveTextContent(
      /Running · provisional/,
    );
    expect(screen.getByTestId("run-cost-drawer-meta").textContent).not.toMatch(
      /\bFinal\b/,
    );

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    rerender(
      <QueryClientProvider client={qc}>
        <RunCostDrawer
          open
          onClose={vi.fn()}
          executionId="exec-1"
          runLabel="Run 2"
          summary={{ ...FINAL_DETAIL, state: "provisional" }}
          detailOverride={{
            ...FINAL_DETAIL,
            state: "provisional",
            cost_final_at: null,
            final_credits: null,
          }}
        />
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("run-cost-drawer-meta")).toHaveTextContent(
      /^Provisional · /,
    );
  });

  it("renders the dated Adjusted · late usage row when cost_adjusted_at is present (Q5)", () => {
    renderDrawer({
      ...FINAL_DETAIL,
      credits: 977,
      final_credits: 965,
      cost_final_at: "2026-12-02T00:11:00Z",
      cost_adjusted_at: "2026-12-02T00:29:00Z",
      late_usage_credits: 12,
    });

    const adjustments = screen.getByTestId("run-cost-adjustments");
    expect(adjustments).toHaveTextContent("Finalized");
    expect(adjustments).toHaveTextContent("965");

    const lateRow = within(adjustments).getByTestId("run-cost-late-usage-row");
    expect(lateRow).toHaveTextContent("Adjusted · late usage");
    expect(lateRow).toHaveTextContent("+12");
  });

  it("shows Cost unavailable (never 0) when pricing fails", () => {
    renderDrawer({
      ...FINAL_DETAIL,
      credits: null,
      state: "provisional",
      reason: "pricing_unavailable",
      by_action: [],
    });

    expect(screen.getByTestId("run-cost-drawer-total")).toHaveTextContent(
      "Cost unavailable",
    );
    expect(screen.getByTestId("run-cost-unavailable")).toBeVisible();
  });

  it.each([
    [
      "names its memory",
      { memory_gib_hours: 48, memory_rate_credits: 0.008 },
      "Credits include memory: 48 GiB-hours at 0.008 / GiB-hour.",
    ],
    ["has an older server", {}, "Credits include memory."],
    [
      "has no memory figures",
      { memory_gib_hours: null, memory_rate_credits: null },
      "Credits include memory.",
    ],
    [
      "has no memory rate",
      { memory_gib_hours: 48, memory_rate_credits: null },
      "Credits include memory.",
    ],
  ])("shows sandbox compute in hours when it %s", (_name, memory, says) => {
    // The generated contract does not name this action, unit and memory yet.
    const sandboxCompute = {
      action: "sandbox compute",
      quantity: 0.1234,
      unit: "vcpu_hours",
      rate_credits: 0.048,
      credits: 0.02,
      ...memory,
    } as unknown as NonNullable<RunCostDetailApi>["by_action"][number];
    renderDrawer({
      ...FINAL_DETAIL,
      by_action: [...FINAL_DETAIL.by_action, sandboxCompute],
    });

    const row = screen.getByTestId("run-cost-action-sandbox compute");
    expect(row).toHaveTextContent("Sandbox compute");
    expect(row).toHaveTextContent("0.12 vCPU-hours");
    expect(row).toHaveTextContent("0.048 / vCPU-hour");
    expect(
      within(row).getByText(`Quantity and rate are for vCPU. ${says}`),
    ).toBeVisible();
    expect(row).not.toHaveTextContent(/\bmin\b/);
  });

  it("renders nothing when billing_off", () => {
    const { container } = renderDrawer({
      ...FINAL_DETAIL,
      credits: null,
      reason: "billing_off",
      by_action: [],
    });
    expect(container).toBeEmptyDOMElement();
  });
});
