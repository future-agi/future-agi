import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import type { RunCostSummaryApi } from "src/generated/api-contracts/api.schemas";
import StoppedAtLimitBanner from "../StoppedAtLimitBanner";

const resumeMutate = vi.fn();
const accessState = { canRun: true, canEdit: true };

vi.mock("src/api/simulate-environments/rerunScenarios", () => ({
  useResumeRun: () => ({
    mutate: resumeMutate,
    isPending: false,
  }),
}));

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => accessState,
}));

const RUN_STOP_COST: RunCostSummaryApi = {
  credits: 500,
  basis: "list_rate",
  state: "final",
  max_credits: 500,
  limit_reached_at: "2026-12-02T00:11:00Z",
  stopped_by: "run_limit",
  not_started: 18,
  final_credits: 500,
  cost_final_at: "2026-12-02T00:11:00Z",
  cost_adjusted_at: null,
  late_usage_credits: null,
  reason: null,
};

function renderBanner(
  cost: RunCostSummaryApi | null,
  overrides: Partial<Parameters<typeof StoppedAtLimitBanner>[0]> = {},
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <StoppedAtLimitBanner
        executionId="exec-1"
        cost={cost}
        policyMaxOverride={2000}
        {...overrides}
      />
    </QueryClientProvider>,
  );
}

describe("StoppedAtLimitBanner", () => {
  beforeEach(() => {
    resumeMutate.mockReset();
    accessState.canRun = true;
  });

  it("renders Stopped at limit and raises limit via useResumeRun with maxCredits", async () => {
    const user = userEvent.setup();
    renderBanner(RUN_STOP_COST);

    expect(screen.getByTestId("stopped-at-limit-banner")).toHaveTextContent(
      "Stopped at limit · 18 calls not started, not charged",
    );

    await user.click(screen.getByTestId("raise-limit-open-btn"));
    const input = screen.getByTestId("raise-limit-input");
    expect(input).toHaveValue("1000");

    await user.clear(input);
    await user.type(input, "400");
    expect(screen.getByTestId("raise-limit-error")).toHaveTextContent(
      /Must be above 500 credits already used/,
    );
    expect(screen.getByTestId("raise-limit-submit-btn")).toBeDisabled();

    await user.clear(input);
    await user.type(input, "2500");
    expect(screen.getByTestId("raise-limit-error")).toHaveTextContent(
      /Cannot exceed the workspace maximum of 2,000 credits per run/,
    );
    expect(screen.getByTestId("raise-limit-submit-btn")).toBeDisabled();

    await user.clear(input);
    await user.type(input, "1200");
    expect(screen.queryByTestId("raise-limit-error")).toBeNull();
    await user.click(screen.getByTestId("raise-limit-submit-btn"));

    expect(resumeMutate).toHaveBeenCalledWith(
      { maxCredits: 1200 },
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
  });

  it("reads a run limit sent as decimal text and raises it with cents", async () => {
    // Stored credit limits are decimals; the API can send them as "120.00".
    const user = userEvent.setup();
    renderBanner(
      {
        ...RUN_STOP_COST,
        credits: 124,
        max_credits: "120.00",
        final_credits: 120,
      } as unknown as RunCostSummaryApi,
      { policyMaxOverride: 130 },
    );

    await user.click(screen.getByTestId("raise-limit-open-btn"));
    const input = screen.getByTestId("raise-limit-input");
    expect(input).toHaveValue("130");

    await user.clear(input);
    await user.type(input, "124");
    expect(screen.getByTestId("raise-limit-error")).toHaveTextContent(
      "Must be above 124 credits already used.",
    );

    await user.clear(input);
    await user.type(input, "124.555");
    expect(screen.getByTestId("raise-limit-error")).toHaveTextContent(
      "Enter a number of credits from 0.01, with up to 2 decimals.",
    );

    await user.clear(input);
    await user.type(input, "124.5");
    expect(screen.queryByTestId("raise-limit-error")).toBeNull();
    await user.click(screen.getByTestId("raise-limit-submit-btn"));
    expect(resumeMutate).toHaveBeenCalledWith(
      { maxCredits: 124.5 },
      expect.any(Object),
    );
  });

  it("renders workspace allowance message and plain Resume for org_limit stops", async () => {
    const user = userEvent.setup();
    renderBanner({
      ...RUN_STOP_COST,
      stopped_by: "org_limit",
      not_started: 6,
    });

    const banner = screen.getByTestId("stopped-at-limit-banner");
    expect(banner).toHaveTextContent(
      "Stopped at workspace allowance · 6 calls not started, not charged",
    );
    expect(
      screen.queryByTestId("raise-limit-open-btn"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("org-limit-resume-btn"));
    expect(resumeMutate).toHaveBeenCalledWith(
      undefined,
      expect.objectContaining({ onError: expect.any(Function) }),
    );
  });

  it("hides action buttons when resumable is false", () => {
    renderBanner(RUN_STOP_COST, { resumable: false });
    expect(screen.getByTestId("stopped-at-limit-banner")).toHaveTextContent(
      "Stopped at limit · 18 calls not started, not charged",
    );
    expect(
      screen.queryByTestId("raise-limit-open-btn"),
    ).not.toBeInTheDocument();
  });

  it("renders nothing when live, not stopped, or billing_off", () => {
    const { container: c1 } = renderBanner(RUN_STOP_COST, { live: true });
    expect(c1).toBeEmptyDOMElement();

    const { container: c2 } = renderBanner({
      ...RUN_STOP_COST,
      stopped_by: null,
    });
    expect(c2).toBeEmptyDOMElement();

    const { container: c3 } = renderBanner({
      ...RUN_STOP_COST,
      reason: "billing_off",
    });
    expect(c3).toBeEmptyDOMElement();
  });
});
