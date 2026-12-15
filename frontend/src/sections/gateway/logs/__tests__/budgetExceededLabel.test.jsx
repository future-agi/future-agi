import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";
import { statusOf } from "../logStatus";
import { errorSourceLabel } from "../errorSource";

// A budget block reads "Budget exceeded", never "rate limit". The gateway
// answers it 429 with error type insufficient_quota (rows stored before that
// kept type rate_limit_error and some carry no category), so the code decides
// as well as the type. A genuine rate limit, and the budget throttle, stay
// rate limits. A provider's own 429 stays a provider error.

const { state } = vi.hoisted(() => ({ state: { detail: {} } }));

vi.mock("../hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../../guardrails/FeedbackWidget", () => ({
  default: () => <div>Feedback widget</div>,
}));

const row = (over) => ({
  id: "r1",
  request_id: "req-1",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 429,
  is_error: true,
  error_message: "Budget exceeded for key",
  latency_ms: 4,
  input_tokens: 0,
  output_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-11T10:02:00Z",
  metadata: {},
  attempts: [],
  ...over,
});

const NEW_SHAPE = row({
  error_code: "budget_exceeded",
  error_type: "insufficient_quota",
  error_category: "budget",
});
const ORG_SHAPE = row({
  error_code: "org_budget_exceeded",
  error_type: "insufficient_quota",
  error_category: "budget",
});
const OLD_SHAPE = row({
  error_code: "org_budget_exceeded",
  error_type: "rate_limit_error",
  error_category: "rate_limit",
});
const NO_CATEGORY = row({
  error_code: "budget_exceeded",
  error_type: "rate_limit_error",
  error_category: null,
});
const BY_TYPE = row({
  error_code: null,
  error_type: "insufficient_quota",
  error_category: "rate_limit",
});
const RATE_LIMIT = row({
  error_code: "rate_limit_exceeded",
  error_type: "rate_limit_error",
  error_category: "rate_limit",
  error_message: "Request refused by the limiter",
});
const THROTTLE = row({
  error_code: "budget_throttled",
  error_type: "rate_limit_error",
  error_category: "rate_limit",
  error_message: "Request refused by the throttle",
});
const PROVIDER_QUOTA = row({
  error_code: null,
  error_type: "insufficient_quota",
  error_category: "provider",
  error_source: "provider",
  error_message: "You exceeded your current quota",
});

const BUDGET_ROWS = [
  ["the new shape", NEW_SHAPE],
  ["the org shape", ORG_SHAPE],
  ["the old shape, keyed on the code", OLD_SHAPE],
  ["a row with no category, keyed on the code", NO_CATEGORY],
  ["the type alone", BY_TYPE],
];

describe("a budget block's status reads Budget exceeded", () => {
  it.each(BUDGET_ROWS)("%s", (_name, log) => {
    const status = statusOf(log);
    expect(status.code).toBe("429");
    expect(status.refusal).toBe("Budget exceeded");
  });

  it.each([
    ["a rate limit", RATE_LIMIT],
    ["the budget throttle", THROTTLE],
  ])("%s keeps the rate limit wording", (_name, log) => {
    expect(statusOf(log).refusal).toBe("Rate limited by your gateway");
  });

  it("a provider's own quota 429 is not a gateway budget block", () => {
    expect(statusOf(PROVIDER_QUOTA).refusal).toBe("");
  });

  it("a 429 with no code or type has no refusal", () => {
    expect(
      statusOf(row({ error_code: null, error_category: null })).refusal,
    ).toBe("");
  });
});

describe("the error source label names a budget block Budget exceeded", () => {
  it.each(BUDGET_ROWS)("%s", (_name, log) => {
    expect(errorSourceLabel(log)).toBe("Budget exceeded");
  });

  it("a rate limit and the throttle read Rate limited by your gateway", () => {
    expect(errorSourceLabel(RATE_LIMIT)).toBe("Rate limited by your gateway");
    expect(errorSourceLabel(THROTTLE)).toBe("Rate limited by your gateway");
  });

  it("a provider quota 429 reads Provider error", () => {
    expect(errorSourceLabel(PROVIDER_QUOTA)).toBe("Provider error");
  });
});

describe("the drawer names a budget block Budget exceeded", () => {
  it.each(BUDGET_ROWS)("%s", (_name, log) => {
    state.detail = log;
    render(<RequestDetailDrawer open logId="r1" onClose={vi.fn()} />);
    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Budget exceeded$/,
    );
    expect(screen.queryByText(/rate limit/i)).not.toBeInTheDocument();
  });

  it("a real rate limit reads Rate limited by your gateway", () => {
    state.detail = RATE_LIMIT;
    render(<RequestDetailDrawer open logId="r1" onClose={vi.fn()} />);
    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Rate limited by your gateway$/,
    );
  });
});
