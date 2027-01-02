import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import type { HarnessRunCostEstimateApi } from "src/generated/api-contracts/api.schemas";
import RunCostSection from "../RunCostSection";
import { validateRunMaxCredits } from "../runCostValidation";
import { inlineRunError, runLimitRefusal } from "../runErrors";
import {
  CREDIT_LIMIT_NOT_A_NUMBER_ERROR,
  CREDIT_LIMIT_TOO_MANY_DECIMALS_ERROR,
  CREDIT_LIMIT_TOO_SMALL_ERROR,
} from "src/api/simulate-environments/runCost";

const ESTIMATE_COST: HarnessRunCostEstimateApi = {
  available: true,
  reason: null,
  low: 4416,
  high: 7296,
  per_call_low: 18.4,
  per_call_high: 30.4,
  basis_runs: 3,
  assumptions: [
    "From 3 earlier runs of this environment at standard rates (lowest and highest per-call average of the last 3 runs).",
    "Your agent's own model and voice-platform minutes aren't included.",
  ],
  max_allowed: 5000,
};

describe("RunCostSection", () => {
  it("omits the cost estimate and renders total calls, workspace max, covers-K warning, and limit note", () => {
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="5000"
        onChange={vi.fn()}
        totalCalls={240}
      />,
    );

    expect(screen.queryByTestId("run-cost-estimate")).toBeNull();
    expect(screen.queryByText("Estimated cost")).toBeNull();
    expect(screen.queryByTestId("run-cost-assumptions")).toBeNull();
    expect(screen.getByTestId("run-cost-total-calls")).toHaveTextContent("240");
    expect(screen.getByTestId("run-cost-max-allowed")).toHaveTextContent(
      "max 5,000 ($5,000.00)",
    );
    expect(screen.getByTestId("run-cost-usd-equivalent")).toHaveTextContent(
      "= $5,000.00 ($1/credit)",
    );
    expect(screen.getByTestId("run-cost-covers")).toHaveTextContent(
      "Covers ~164 of 240 calls",
    );
    expect(screen.getByTestId("run-cost-limit-note")).toHaveTextContent(
      /Pending evaluations count toward the limit at standard rates/,
    );
  });

  it("omits covers-K warning when limit covers the high end", () => {
    render(
      <RunCostSection
        cost={{
          ...ESTIMATE_COST,
          low: 250,
          high: 250,
          per_call_low: 25,
          per_call_high: 25,
          basis_runs: 1,
          max_allowed: null,
        }}
        value="400"
        onChange={vi.fn()}
        totalCalls={10}
      />,
    );

    expect(screen.queryByTestId("run-cost-estimate")).toBeNull();
    expect(screen.queryByTestId("run-cost-covers")).toBeNull();
  });

  it("shows the total calls next to the estimate", () => {
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="5000"
        onChange={vi.fn()}
        totalCalls={2000}
      />,
    );

    expect(screen.getByTestId("run-cost-total-calls")).toHaveTextContent(
      "2,000",
    );
  });

  it("leaves the total out when the calls are unknown", () => {
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="5000"
        onChange={vi.fn()}
        totalCalls={null}
      />,
    );

    expect(screen.queryByTestId("run-cost-total-calls")).toBeNull();
  });

  it("allows starting without a limit when reason is no_history and omits estimate", () => {
    const cost: HarnessRunCostEstimateApi = {
      available: false,
      reason: "no_history",
      low: null,
      high: null,
      per_call_low: null,
      per_call_high: null,
      basis_runs: 0,
      assumptions: [],
      max_allowed: null,
    };

    render(<RunCostSection cost={cost} value="" onChange={vi.fn()} />);

    expect(screen.queryByTestId("run-cost-estimate")).toBeNull();
    expect(screen.queryByTestId("run-cost-unavailable-reason")).toBeNull();
    expect(validateRunMaxCredits("", cost)).toEqual({
      value: null,
      error: null,
    });
  });

  it("blocks with a limit for no_price, allows without one, and omits estimate", () => {
    const cost: HarnessRunCostEstimateApi = {
      available: false,
      reason: "no_price",
      low: null,
      high: null,
      per_call_low: null,
      per_call_high: null,
      basis_runs: 0,
      assumptions: [],
      max_allowed: null,
    };

    const { rerender } = render(
      <RunCostSection cost={cost} value="1300" onChange={vi.fn()} voice />,
    );

    expect(screen.queryByTestId("run-cost-unavailable-reason")).toBeNull();
    expect(screen.getByTestId("run-cost-error")).toHaveTextContent(
      /No price is set for voice simulation/,
    );
    expect(validateRunMaxCredits("1300", cost, true).error).toMatch(
      /No price is set for voice simulation/,
    );

    rerender(<RunCostSection cost={cost} value="" onChange={vi.fn()} voice />);
    expect(screen.queryByTestId("run-cost-error")).toBeNull();
    expect(validateRunMaxCredits("", cost, true)).toEqual({
      value: null,
      error: null,
    });
  });

  it("displays visible inline RL cost guidance without promising 0%", () => {
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value=""
        onChange={vi.fn()}
        totalCalls={10}
      />,
    );

    const basis = screen.getByTestId("run-cost-basis-note");
    expect(basis).toHaveTextContent(/sandbox minutes/i);
    expect(basis).toHaveTextContent(/model credits/i);
    expect(basis.textContent).not.toMatch(/0%/);
  });

  it("hides completely when reason is billing_off", () => {
    const { container } = render(
      <RunCostSection
        cost={{
          available: false,
          reason: "billing_off",
          low: null,
          high: null,
          per_call_low: null,
          per_call_high: null,
          basis_runs: 0,
          assumptions: [],
          max_allowed: null,
        }}
        value=""
        onChange={vi.fn()}
      />,
    );

    expect(container).toBeEmptyDOMElement();
  });

  it("rejects values above workspace max_allowed and inputs the API refuses", async () => {
    const onChange = vi.fn();
    render(
      <RunCostSection
        cost={ESTIMATE_COST}
        value="6000"
        onChange={onChange}
        totalCalls={240}
      />,
    );

    expect(screen.getByTestId("run-cost-error")).toHaveTextContent(
      "Cannot exceed the workspace maximum of 5,000 credits per run.",
    );
    expect(screen.queryByTestId("run-cost-covers")).toBeNull();

    const user = userEvent.setup();
    await user.type(screen.getByTestId("run-max-credits-input"), "1");
    expect(onChange).toHaveBeenCalled();

    expect(validateRunMaxCredits("0", ESTIMATE_COST).error).toBe(
      CREDIT_LIMIT_TOO_SMALL_ERROR,
    );
    expect(validateRunMaxCredits("abc", ESTIMATE_COST).error).toBe(
      CREDIT_LIMIT_NOT_A_NUMBER_ERROR,
    );
    expect(validateRunMaxCredits("1.234", ESTIMATE_COST).error).toBe(
      CREDIT_LIMIT_TOO_MANY_DECIMALS_ERROR,
    );
    expect(validateRunMaxCredits("12.5", ESTIMATE_COST)).toEqual({
      value: 12.5,
      error: null,
    });
  });

  it("prices a credit at $1 and reads the workspace maximum sent as decimal text", () => {
    // Stored credit limits are decimals; the API can send them as "130.00".
    const cost = {
      ...ESTIMATE_COST,
      high: "150.00",
      per_call_high: "25.00",
      max_allowed: "130.00",
    } as unknown as HarnessRunCostEstimateApi;
    const { rerender } = render(
      <RunCostSection cost={cost} value="" onChange={vi.fn()} totalCalls={6} />,
    );

    expect(screen.getByTestId("run-max-credits-input")).toHaveAttribute(
      "placeholder",
      "130",
    );
    expect(screen.getByTestId("run-cost-max-allowed")).toHaveTextContent(
      "max 130 ($130.00)",
    );
    expect(screen.getByTestId("run-cost-usd-equivalent")).toHaveTextContent(
      "= $130.00 ($1/credit)",
    );
    expect(screen.getByTestId("run-cost-covers")).toHaveTextContent(
      "Covers ~5 of 6 calls",
    );

    rerender(
      <RunCostSection
        cost={cost}
        value="200"
        onChange={vi.fn()}
        totalCalls={6}
      />,
    );
    expect(screen.getByTestId("run-cost-error")).toHaveTextContent(
      "Cannot exceed the workspace maximum of 130 credits per run.",
    );

    rerender(
      <RunCostSection
        cost={cost}
        value="100"
        onChange={vi.fn()}
        totalCalls={6}
      />,
    );
    expect(screen.queryByTestId("run-cost-error")).toBeNull();
    expect(screen.getByTestId("run-cost-usd-equivalent")).toHaveTextContent(
      "= $100.00 ($1/credit)",
    );
    expect(screen.getByTestId("run-cost-covers")).toHaveTextContent(
      "Covers ~4 of 6 calls",
    );
  });

  it("says a credit is $1.00 in the Stop at help", async () => {
    const user = userEvent.setup();
    render(
      <RunCostSection cost={ESTIMATE_COST} value="5000" onChange={vi.fn()} />,
    );

    await user.hover(screen.getByLabelText("How the run limit works"));
    const help = await screen.findByRole("tooltip");
    expect(help).toHaveTextContent("1 simulation credit = $1.00");
    expect(help).not.toHaveTextContent("$0.01");
  });

  it("maps 422 run-limit error codes to human-readable messages with no raw codes", () => {
    const overPolicy = {
      statusCode: 422,
      error: "run_limit_over_policy",
      max_allowed: 5000,
    };
    expect(inlineRunError(overPolicy)).toBe(overPolicy);
    expect(runLimitRefusal(overPolicy)).toContain("5,000 credits per run");
    expect(runLimitRefusal(overPolicy)).not.toContain("run_limit_over_policy");
    expect(runLimitRefusal({ ...overPolicy, max_allowed: "130.00" })).toContain(
      "maximum of 130 credits per run",
    );

    const unpriced = { statusCode: 422, error: "run_limit_unpriced" };
    expect(inlineRunError(unpriced)).toBe(unpriced);
    expect(runLimitRefusal(unpriced)).toMatch(/No price is set/);
    expect(runLimitRefusal(unpriced)).not.toContain("run_limit_unpriced");

    const unavailable = { statusCode: 422, error: "run_limit_unavailable" };
    expect(inlineRunError(unavailable)).toBe(unavailable);
    expect(runLimitRefusal(unavailable)).toMatch(/cloud billing/);
    expect(runLimitRefusal(unavailable)).not.toContain("run_limit_unavailable");

    const unread = { statusCode: 422, error: "usage_check_failed" };
    expect(inlineRunError(unread)).toBe(unread);
    expect(runLimitRefusal(unread)).toMatch(/Try again/);
    expect(runLimitRefusal(unread)).not.toContain("usage_check_failed");
  });
});
