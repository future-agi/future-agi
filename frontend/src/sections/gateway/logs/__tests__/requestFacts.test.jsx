import React from "react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import { GatewayValue } from "../columns/GatewayCell";
import RequestDetailDrawer from "../RequestDetailDrawer";
import { statusOf } from "../logStatus";

const state = vi.hoisted(() => ({ detail: null }));
vi.mock("../hooks/useRequestDetail", () => ({
  default: () => ({
    data: { status: true, result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("../../guardrails/FeedbackWidget", () => ({ default: () => null }));

// Rows in the shape the API answers (RequestFactsSerializer in
// futureagi/agentcc/serializers/request_log.py): agent_recorded is true for a
// kept agent context, false for one sent before it was kept, null for none.
const ROW = {
  id: "log-1",
  request_id: "req-1",
  model: "gpt-4o",
  provider: "openai",
  resolved_model: "gpt-4o",
  latency_ms: 100,
  started_at: "2026-12-20T10:00:00Z",
  input_tokens: 1,
  output_tokens: 1,
  total_tokens: 2,
  cost: "0.000100",
  status_code: 200,
  is_stream: false,
  is_error: false,
  error_message: "",
  cache_hit: false,
  fallback_used: false,
  guardrail_triggered: false,
  api_key_id: "",
  user_id: "",
  session_id: "",
  routing_strategy: "",
  metadata: {},
  agent_recorded: null,
  agent_id: null,
  agent_run_id: null,
  agent_parent_run_id: null,
  agent_root_run_id: null,
  agent_step: null,
  agent_workflow: null,
  agent_env: null,
  agent_framework: null,
  error_category: null,
  error_source: null,
  error_code: null,
  error_classes: [],
  policy_variant: null,
  billing_mode: null,
  agent: null,
  routing: null,
};
const NOT_KEPT = {
  ...ROW,
  agent_recorded: false,
  metadata: { agent_tagged: "true" },
};
const KEPT = {
  ...ROW,
  agent_recorded: true,
  agent_id: "planner",
  agent_run_id: "run-7",
  agent_step: "plan",
  error_classes: ["timeout", "upstream_5xx"],
  policy_variant: "candidate",
  agent: {
    agent_id: "planner",
    run_id: "run-7",
    parent_run_id: "run-1",
    step: "plan",
    step_source: "header",
  },
  routing: { policy_version: "v3", policy_variant: "candidate" },
};

const show = (element) =>
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter>{element}</MemoryRouter>
    </ThemeProvider>,
  );

const openDrawer = (detail) => {
  state.detail = detail;
  return show(<RequestDetailDrawer open logId={detail.id} onClose={vi.fn()} />);
};

const section = (name) =>
  within(screen.getByRole("heading", { name }).closest("section"));

describe("the Agent, Step and Run columns", () => {
  it.each(["agentId", "agentStep", "agentRunId"])(
    "%s says when the agent was not recorded, and shows a dash when none was sent",
    (column) => {
      const { unmount } = show(<GatewayValue column={column} log={NOT_KEPT} />);
      expect(screen.getByText("Not recorded")).toBeInTheDocument();
      expect(screen.queryByRole("link")).toBeNull();
      unmount();
      show(<GatewayValue column={column} log={ROW} />);
      expect(screen.queryByText("Not recorded")).toBeNull();
      expect(screen.getByText("—")).toBeInTheDocument();
    },
  );

  it("link a recorded run to its page", () => {
    show(<GatewayValue column="agentRunId" log={KEPT} />);
    expect(screen.getByRole("link")).toHaveAttribute(
      "href",
      "/dashboard/gateway/runs/run-7",
    );
  });
});

describe("the request drawer", () => {
  it("shows the agent, its runs, the variant and the error classes", () => {
    openDrawer(KEPT);
    const agent = section("Agent");
    expect(
      agent
        .getAllByRole("link", { name: "Open run" })
        .map((link) => link.getAttribute("href")),
    ).toEqual([
      "/dashboard/gateway/runs/run-7",
      "/dashboard/gateway/runs/run-1",
    ]);
    expect(agent.getByText("plan (header)")).toBeInTheDocument();
    const routing = section("Routing");
    expect(routing.getByText("Policy variant")).toBeInTheDocument();
    expect(routing.getByText("Candidate")).toBeInTheDocument();
    expect(routing.getByText("Timeout, Upstream 5xx")).toBeInTheDocument();
  });

  it("says that an older request's agent was not recorded", () => {
    openDrawer(NOT_KEPT);
    expect(section("Agent").getByText(/^Not recorded\./)).toBeInTheDocument();
  });

  it("has no Agent section for a request that sent none", () => {
    openDrawer(ROW);
    expect(screen.queryByRole("heading", { name: "Agent" })).toBeNull();
    expect(screen.queryByText("Policy variant")).toBeNull();
    expect(screen.queryByText("Error class")).toBeNull();
  });
});

it("names a refusal from the API's own fields", () => {
  const refused = { ...ROW, status_code: 429, is_error: true };
  expect(
    statusOf({
      ...refused,
      error_category: "budget",
      error_code: "org_budget_exceeded",
      error_source: "gateway",
    }).refusal,
  ).toBe("Budget exceeded");
  expect(statusOf({ ...refused, error_category: "rate_limit" }).refusal).toBe(
    "Rate limited by your gateway",
  );
  // A property of the caller's with the same name is not one.
  expect(
    statusOf({ ...refused, metadata: { error_category: "budget" } }).refusal,
  ).toBe("");
});
