import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";

// A 429 reads as who stopped it: the drawer names the log's error_category
// above the message ("Budget exceeded", "Rate limited by your
// gateway", "Provider error"), in place of the error-source label. A 429
// stored before the category was recorded keeps today's label.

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

const LIMITED = {
  id: "limited",
  request_id: "req-limited-429",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 429,
  is_error: true,
  error_code: "budget_exceeded",
  error_source: "gateway",
  error_message: "budget exceeded for this key",
  latency_ms: 4,
  input_tokens: 0,
  output_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-20T10:00:00Z",
  metadata: { billing_mode: "byok" },
  billing: { mode: "byok" },
  attempts: [],
};

const openDrawer = (detail) => {
  state.detail = detail;
  render(<RequestDetailDrawer open logId={detail.id} onClose={vi.fn()} />);
};

const drawerText = () => document.body.textContent;

// The label is on screen, before the message, and the message still shows.
const expectLabelAboveMessage = (label, message) => {
  expect(screen.getAllByText(label).length).toBeGreaterThan(0);
  expect(screen.getByRole("alert")).toHaveTextContent(message);
  const text = drawerText();
  expect(text.indexOf(label)).toBeGreaterThanOrEqual(0);
  expect(text.indexOf(label)).toBeLessThan(text.indexOf(message));
};

describe("a 429's drawer names its category above the message", () => {
  it("reads Budget exceeded for a budget category", () => {
    openDrawer({ ...LIMITED, error_category: "budget" });
    expectLabelAboveMessage(
      "Budget exceeded",
      "budget exceeded for this key",
    );
    expect(drawerText()).not.toContain("Refused by the gateway");
  });

  it("reads Rate limited by your gateway for a rate_limit category", () => {
    openDrawer({
      ...LIMITED,
      error_code: "rate_limit_exceeded",
      error_category: "rate_limit",
      error_message: "rate limit exceeded for this key",
    });
    expectLabelAboveMessage(
      "Rate limited by your gateway",
      "rate limit exceeded for this key",
    );
    expect(drawerText()).not.toContain("Refused by the gateway");
  });

  it("reads Provider error for a provider's own 429", () => {
    openDrawer({
      ...LIMITED,
      error_code: "rate_limit_exceeded",
      error_source: "provider",
      error_category: "provider",
      error_message: "Rate limit reached for requests",
    });
    expectLabelAboveMessage(
      "Provider error",
      "Rate limit reached for requests",
    );
    expect(drawerText()).not.toContain("Rate limited by your gateway");
    expect(drawerText()).not.toContain("Error from openai");
  });
});

// A budget code now reads Budget exceeded without a category (supersedes per
// "A budget block reads Budget exceeded in the gateway logs, whatever its
// category"); a gateway 429 with any other code keeps today's label.
describe("a 429 without a category keeps today's label", () => {
  it.each([null, undefined, ""])(
    "error_category %s reads Refused by the gateway",
    (category) => {
      openDrawer({
        ...LIMITED,
        error_code: "upstream_refused",
        error_category: category,
      });
      expect(screen.getByTestId("error-source")).toHaveTextContent(
        /^Refused by the gateway$/,
      );
      expect(drawerText()).not.toContain("Budget exceeded");
      expect(drawerText()).not.toContain("Rate limited by your gateway");
    },
  );

  it("a provider 429 without a category still names the provider", () => {
    openDrawer({
      ...LIMITED,
      error_source: "provider",
      error_category: null,
      error_message: "Rate limit reached for requests",
    });
    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Error from openai$/,
    );
    expect(drawerText()).not.toContain("Provider error");
  });
});
