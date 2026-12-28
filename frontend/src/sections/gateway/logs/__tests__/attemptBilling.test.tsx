import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";

// The billing word of an attempt, in the drawer's timeline and in its attempt
// details, for a stream that ended before its cost was known. The gateway logs
// such a request as waiting (cost_pending), with no cost on its attempts, and
// the cost that comes later changes only the request.

type Row = Record<string, unknown>;

const detail = vi.hoisted(() => ({
  state: {
    data: null as null | { result: Record<string, unknown> },
    isLoading: false,
    error: null,
    refetch: () => {},
  },
}));

vi.mock("../hooks/useRequestDetail", () => ({ default: () => detail.state }));
vi.mock("../../guardrails/FeedbackWidget", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal<Row>()),
  isGatewayPageHidden: () => false,
}));

const PENDING = "Cost not known yet";

const STOPPED = {
  attempt_id: "stopped",
  index: 1,
  kind: "primary",
  provider: "openrouter",
  model: "anthropic/claude-sonnet-5.5",
  credential_type: "managed",
  status_code: 200,
  outcome: "success",
  started_at: "2026-12-27T05:08:45.010Z",
  latency_ms: 480,
  prompt_tokens: 20,
  completion_tokens: 10,
  usage_estimated: true,
  billable: true,
  billed_cost_micros: null,
  upstream_cost_micros: null,
  cost_source: "",
};

const FAILED = {
  ...STOPPED,
  attempt_id: "failed",
  status_code: 502,
  outcome: "error",
  error_class: "upstream_5xx",
  billable: false,
  usage_estimated: false,
};

const row = (cost: string, source: string, over: Row = {}) => ({
  id: "0daa66e9",
  request_id: "01M74YH0111AAH49XKQWGW0PJA",
  model: "anthropic/claude-sonnet-5.5",
  provider: "openrouter",
  status_code: 499,
  latency_ms: 503,
  started_at: "2026-12-27T05:08:45.000Z",
  is_stream: true,
  is_error: true,
  cost,
  cost_source: source,
  metadata: { call_end: "client_cancelled", cost_source: source },
  request_headers: {},
  response_headers: {},
  attempts: [STOPPED],
  billing: { mode: "managed", billed: cost, cost_source: source },
  agent: {},
  routing: {},
  ...over,
});

const waiting = (over: Row = {}) =>
  row("0.000000", "unpriced", {
    metadata: {
      call_end: "client_cancelled",
      cost_source: "unpriced",
      cost_pending: true,
    },
    ...over,
  });

const WORDS = /Billed|Not billed|Cost not known yet/g;

/** The billing words of each attempt in both places, and each attempt's cost. */
async function readAttempts(log: Row) {
  detail.state.data = { result: log };
  render(<RequestDetailDrawer logId="0daa66e9" open onClose={() => {}} />);
  await userEvent.click(
    screen.getByRole("button", { name: "Show attempt details" }),
  );
  const items = (name: string) =>
    within(screen.getByRole("list", { name })).getAllByRole("listitem");
  const words = (item: HTMLElement) => item.textContent?.match(WORDS) ?? [];
  const attempts = items("Attempts");
  return {
    timeline: items("Request timeline")
      .filter((item) => item.dataset.kind === "attempt")
      .map(words),
    details: attempts.map(words),
    costs: attempts.map(
      (item) => within(item).getByText(/^Cost [—$]/).textContent,
    ),
  };
}

describe("The attempt a call ended on, when only the request has its cost", () => {
  it("says the cost is not known yet while the request waits for it", async () => {
    expect(await readAttempts(waiting())).toEqual({
      timeline: [[PENDING]],
      details: [[PENDING]],
      costs: ["Cost —"],
    });
  });

  it("is billed once the cost came", async () => {
    expect(await readAttempts(row("0.002100", "provider_reported"))).toEqual({
      timeline: [["Billed"]],
      details: [["Billed"]],
      costs: ["Cost —"],
    });
  });

  it("is billed when the gateway charged its own amount in the end", async () => {
    expect(await readAttempts(row("0.005292", "catalog_max"))).toEqual({
      timeline: [["Billed"]],
      details: [["Billed"]],
      costs: ["Cost —"],
    });
  });

  it.each([
    ["the cost came as zero", row("0.000000", "provider_reported")],
    ["no price was found", row("0.000000", "unpriced")],
    ["the cost is only an estimate", row("0.000006", "unpriced")],
  ])("is not billed when %s", async (_, log) => {
    expect(await readAttempts(log)).toEqual({
      timeline: [[]],
      details: [["Not billed"]],
      costs: ["Cost $0.00"],
    });
  });

  it("reads the same for an attempt that is logged as cancelled", async () => {
    const attempts = [{ ...STOPPED, outcome: "cancelled" }];
    expect((await readAttempts(waiting({ attempts }))).details).toEqual([
      [PENDING],
    ]);
  });
});

describe("An attempt before the one a call ended on", () => {
  const attempts = [FAILED, { ...STOPPED, index: 2 }];

  it("is not billed while the request waits", async () => {
    expect(await readAttempts(waiting({ attempts }))).toEqual({
      timeline: [[], [PENDING]],
      details: [["Not billed"], [PENDING]],
      costs: ["Cost $0.00", "Cost —"],
    });
  });

  it("is not billed after the cost came, even in a billable slot", async () => {
    const log = row("0.002100", "provider_reported", {
      attempts: [{ ...FAILED, billable: true }, attempts[1]],
    });
    expect(await readAttempts(log)).toEqual({
      timeline: [[], ["Billed"]],
      details: [["Not billed"], ["Billed"]],
      costs: ["Cost $0.00", "Cost —"],
    });
  });

  it("is not billed by the charge at the hold of the last attempt", async () => {
    const log = row("0.005292", "catalog_max", {
      attempts: [{ ...FAILED, billable: true }, attempts[1]],
      metadata: {
        call_end: "client_cancelled",
        cost_source: "catalog_max",
        billing_mode: "managed",
        usage_unreadable: "dispatched_without_usage",
      },
    });
    expect(await readAttempts(log)).toEqual({
      timeline: [[], ["Billed"]],
      details: [["Not billed"], ["Billed"]],
      costs: ["Cost $0.00", "Cost —"],
    });
  });

  it("stays billed with a charge of its own", async () => {
    const paid = {
      ...FAILED,
      billable: true,
      billed_cost_micros: 1050,
      cost_source: "provider_reported",
    };
    const log = row("0.001050", "provider_reported", {
      attempts: [paid, attempts[1]],
    });
    expect((await readAttempts(log)).details).toEqual([
      ["Billed"],
      ["Not billed"],
    ]);
  });
});
