import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import RequestDetailDrawer from "./RequestDetailDrawer";

const { detail, mockEnqueueSnackbar } = vi.hoisted(() => ({
  detail: { current: null },
  mockEnqueueSnackbar: vi.fn(),
}));

// These tests cover run links: the Runs pages are routed. RunLink.test
// covers the plain-text run id a hidden Runs page (shell/page-status.js)
// would show instead.
vi.mock("../shell/page-status", async (importOriginal) => {
  const actual = /** @type {typeof import("../shell/page-status")} */ (
    await importOriginal()
  );
  return {
    ...actual,
    isGatewayPageHidden: (page) =>
      page === "runs" ? false : actual.isGatewayPageHidden(page),
  };
});
vi.mock("./hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: detail.current },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../guardrails/FeedbackWidget", () => ({ default: () => null }));

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

// A log from before log entry v2, as D1's detail endpoint returns it: the v2
// blocks are present but hold nothing, and there are no attempts.
const OLD_LOG = {
  id: "log-old",
  request_id: "req-old-1234567890",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  latency_ms: 300,
  input_tokens: 10,
  output_tokens: 20,
  cost: "0.000500",
  started_at: "2026-05-21T10:02:00Z",
  is_stream: false,
  cache_hit: false,
  fallback_used: false,
  guardrail_triggered: false,
  is_error: false,
  routing_strategy: "cost",
  resolved_model: "gpt-4o-mini",
  api_key_id: "key-1",
  user_id: "user-1",
  session_id: "session-1",
  metadata: {},
  generation_id: null,
  attempt_count: 1,
  attempts: [],
  billing: {
    mode: null,
    credential_type: null,
    cost_upstream: null,
    cost_markup: null,
    billed: "0.000500",
    cost_source: null,
    usage_estimated: null,
  },
  agent: {
    framework: null,
    agent_id: null,
    agent_version: null,
    run_id: null,
    parent_run_id: null,
    root_run_id: null,
    task_id: null,
    workflow: null,
    step: null,
    step_source: null,
    turn: null,
    env: null,
    budget_scope: null,
    identity_source: null,
  },
  routing: {
    policy_version: null,
    policy_variant: null,
    catalog_snapshot_id: null,
    auto_routed: false,
  },
  guardrail: null,
};

const ATTEMPT = {
  index: 1,
  attempt_id: "req-v2.1",
  kind: "primary",
  reason: "",
  provider: "openrouter",
  model: "anthropic/claude-sonnet-5.5",
  endpoint_id: "anthropic",
  credential_type: "managed",
  status_code: 200,
  outcome: "success",
  latency_ms: 840,
  ttfb_ms: 200,
  prompt_tokens: 100,
  completion_tokens: 50,
  upstream_cost_micros: 1200,
  billed_cost_micros: 1260,
  billable: true,
};

const AUTO_DECISION = {
  model: "anthropic/claude-sonnet-5.5",
  provider: "openrouter",
  task_tier: "standard",
  complexity: 12,
  preference: "balanced",
  considered: 20,
  ranked: [],
  affinity: "broken:switch_paid",
  constraints: {
    call_cap_usd: 0.05,
    deadline_ms: 3000,
    require: ["tools", "json"],
    route_hint: "cost",
    data_policy: "zdr",
    request_provider: "openrouter",
  },
};

const V2_LOG = {
  ...OLD_LOG,
  id: "log-v2",
  request_id: "req-v2",
  generation_id: "req-v2",
  model: "auto",
  attempt_count: 2,
  attempts: [
    ATTEMPT,
    {
      ...ATTEMPT,
      index: 2,
      attempt_id: "req-v2.2",
      kind: "hedge",
      outcome: "discarded",
      billable: false,
    },
  ],
  metadata: {
    billing_mode: "managed",
    cost_base: "0.0012",
    cost_markup_percent: "5",
    cost_source: "provider_reported",
    auto_model: "anthropic/claude-sonnet-5.5",
    auto_task_tier: "standard",
    auto_decision: JSON.stringify(AUTO_DECISION),
  },
  billing: {
    ...OLD_LOG.billing,
    mode: "managed",
    credential_type: "managed",
    cost_upstream: "0.00120000",
    cost_markup: "0.00006000",
    cost_source: "provider_reported",
    usage_estimated: true,
  },
  agent: {
    ...OLD_LOG.agent,
    framework: "omega",
    agent_id: "planner",
    agent_version: "3",
    run_id: "run/7",
    parent_run_id: "run-6",
    root_run_id: "root-1",
    task_id: "task-9",
    workflow: "research",
    step: "act",
    step_source: "header",
    turn: 4,
    env: "staging",
    budget_scope: "ledger-1",
  },
  routing: {
    policy_version: "v12",
    policy_variant: "candidate",
    catalog_snapshot_id: "snap-42",
    auto_routed: true,
  },
};

const openDrawer = () =>
  render(<RequestDetailDrawer open logId="x" onClose={vi.fn()} />);

const section = (heading) =>
  // Each block is a DetailSection (<section>), headed by its h3.
  screen.getByRole("heading", { name: heading }).closest("section");

describe("RequestDetailDrawer, request explorer v2", () => {
  beforeEach(() => {
    mockEnqueueSnackbar.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders an old log exactly as before: no attempts, agent, policy or copy button", () => {
    detail.current = OLD_LOG;
    openDrawer();
    expect(screen.getByText("Strategy")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /^Attempts/ })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Agent" })).toBeNull();
    expect(screen.queryByText("Policy")).toBeNull();
    expect(screen.queryByText("Catalog snapshot")).toBeNull();
    expect(screen.queryByRole("heading", { name: "Billing" })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Copy generation id" }),
    ).toBeNull();
    // Only flags that are true are shown.
    expect(screen.queryByText("Fallback used")).toBeNull();
  });

  it("opens the attempt details from the Overview tab", async () => {
    const user = userEvent.setup();
    detail.current = V2_LOG;
    openDrawer();
    expect(screen.queryByRole("list", { name: "Attempts" })).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Show attempt details" }),
    );
    const list = screen.getByRole("list", { name: "Attempts" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(within(rows[1]).getByText("Hedge")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Discarded")).toBeInTheDocument();
  });

  // The header and the timeline name a
  // managed request's provider "Future AGI managed"; the upstream it was
  // bought from appears only in the technical Attempt details.
  it("names a managed request's provider Future AGI managed; the upstream only in Attempt details", async () => {
    const user = userEvent.setup();
    detail.current = { ...V2_LOG, provider: "openrouter" };
    openDrawer();
    expect(screen.getByText("· Future AGI")).toBeInTheDocument();
    expect(screen.queryByText("· openrouter")).toBeNull();
    const timeline = screen.getByRole("list", { name: "Request timeline" });
    expect(within(timeline).getAllByText(/Future AGI/).length).toBeGreaterThan(
      0,
    );
    expect(within(timeline).queryByText(/openrouter/)).toBeNull();
    await user.click(
      screen.getByRole("button", { name: "Show attempt details" }),
    );
    const attempts = screen.getByRole("list", { name: "Attempts" });
    expect(within(attempts).getAllByText(/openrouter/).length).toBe(2);
  });

  it("keeps an own-key request's provider name in the header", () => {
    detail.current = {
      ...OLD_LOG,
      provider: "openrouter",
      billing: { ...OLD_LOG.billing, mode: "byok" },
    };
    openDrawer();
    expect(screen.getByText("· OpenRouter")).toBeInTheDocument();
  });

  it("shows readable agent context without printing the agent reference", async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    const agentId = "e6b4ee20-4c73-4ade-ae57-49bb6c38f0d5";
    detail.current = {
      ...V2_LOG,
      agent: {
        ...V2_LOG.agent,
        agent_id: agentId,
        agent_name: "Research planner",
      },
    };
    openDrawer();
    const agent = section("Agent");
    expect(agent).not.toHaveTextContent(agentId);
    expect(agent).toHaveTextContent("Research planner");
    await user.click(
      within(agent).getByRole("button", { name: "Copy agent reference" }),
    );
    expect(writeText).toHaveBeenCalledWith(agentId);
  });

  it("shows the agent context with run links", () => {
    detail.current = V2_LOG;
    openDrawer();
    const agent = section("Agent");

    expect(agent).toHaveTextContent("Version 3 · omega");
    expect(agent).not.toHaveTextContent("planner");

    // A raw run id is not content: each run is an "Open run" link with a
    // "Copy ... reference" beside it.
    const links = within(agent).getAllByRole("link", { name: "Open run" });
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/dashboard/gateway/runs/run%2F7",
      "/dashboard/gateway/runs/run-6",
      "/dashboard/gateway/runs/root-1",
    ]);
    for (const name of [
      "Copy agent reference",

      "Copy run reference",
      "Copy parent run reference",
      "Copy root run reference",
      "Copy task reference",
    ]) {
      expect(within(agent).getByRole("button", { name })).toBeInTheDocument();
    }
    expect(agent).not.toHaveTextContent(/run\/7|run-6|root-1|task-9/);
    // Label and value columns: each label's row holds its value.
    for (const [label, value] of [
      ["Workflow", "research"],
      ["Turn", "4"],
      ["Environment", "staging"],
      ["Budget scope", "ledger-1"],
    ]) {
      expect(
        within(agent).getByText(label).parentElement,
        label,
      ).toHaveTextContent(value);
    }
  });

  it("shows step, affinity, constraints and catalog snapshot without a policy in the auto block", () => {
    detail.current = V2_LOG;
    openDrawer();
    const auto = section("Auto routing");
    expect(within(auto).getByText("Step").parentElement).toHaveTextContent(
      "act (header)",
    );
    expect(within(auto).getByText("Affinity").parentElement).toHaveTextContent(
      "Broken: switch_paid",
    );
    const constraints = within(auto).getByText("Constraints").parentElement;
    expect(constraints).toHaveTextContent("Call cap $0.05");
    expect(constraints).toHaveTextContent("Deadline 3.00s");
    expect(constraints).toHaveTextContent("Requires tools, json");
    expect(constraints).toHaveTextContent("Route hint cost");
    expect(constraints).toHaveTextContent("Data policy zdr");
    expect(constraints).toHaveTextContent("Provider openrouter");
    // Routing policies have no page on this console (Policies is hidden), so
    // a request names no policy version; its variant reads as the filter's.
    expect(within(auto).queryByText("Policy")).toBeNull();
    expect(screen.queryByText(/v12/)).toBeNull();
    expect(
      within(auto).getByText("Policy variant").parentElement,
    ).toHaveTextContent("Candidate");
    expect(
      within(auto).getByText("Catalog snapshot").parentElement,
    ).not.toHaveTextContent("snap-42");
    // Shown once, in the auto block, not again under Routing.
    expect(screen.getAllByText("Catalog snapshot")).toHaveLength(1);
  });

  it("leaves out the affinity and constraints today's decisions do not carry", () => {
    const today = { ...AUTO_DECISION };
    delete today.affinity;
    delete today.constraints;
    detail.current = {
      ...V2_LOG,
      metadata: { ...V2_LOG.metadata, auto_decision: JSON.stringify(today) },
      agent: { ...V2_LOG.agent, step: null, step_source: null },
    };
    openDrawer();
    const auto = section("Auto routing");
    expect(within(auto).queryByText("Affinity")).toBeNull();
    expect(within(auto).queryByText("Constraints")).toBeNull();
    expect(within(auto).queryByText("Step")).toBeNull();
    expect(within(auto).getByText("Catalog snapshot")).toBeInTheDocument();
  });

  it("shows the catalog snapshot under Routing, and no policy, for a request that did not use auto", () => {
    detail.current = {
      ...V2_LOG,
      metadata: { billing_mode: "managed" },
      routing: { ...V2_LOG.routing, auto_routed: false },
    };
    openDrawer();
    expect(screen.queryByRole("heading", { name: "Auto routing" })).toBeNull();
    const routing = section("Routing");
    expect(within(routing).queryByText("Policy")).toBeNull();
    expect(screen.queryByText(/\(stable\)|\(candidate\)|v12/)).toBeNull();
    expect(
      within(routing).getByText("Policy variant").parentElement,
    ).toHaveTextContent("Candidate");
    expect(
      within(routing).getByText("Catalog snapshot").parentElement,
    ).not.toHaveTextContent("snap-42");
  });

  // An own-key request the gateway found no price for
  // showed $0.00 next to "Price source: No price found". Unknown is not free.
  it("an unpriced request reads an em dash for its cost, with No price found, never $0.00", () => {
    detail.current = {
      ...OLD_LOG,
      cost: "0",
      cost_source: "unpriced",
      metadata: { billing_mode: "byok", cost_source: "unpriced" },
      billing: {
        ...OLD_LOG.billing,
        mode: "byok",
        billed: "0",
        cost_source: "unpriced",
      },
    };
    openDrawer();
    const summary = within(screen.getByRole("group", { name: "Summary" }))
      .getByText("Cost")
      .closest("dl > div");
    expect(summary).toHaveTextContent(/^Cost—No price found$/);
    const billing = section("Billing");
    // The Price source row right under it names why.
    const cost = within(billing).getByText("Cost").parentElement;
    expect(cost).toHaveTextContent(/^Cost—/);
    expect(cost).not.toHaveTextContent("$");
    expect(
      within(billing).getByText("Price source").parentElement,
    ).toHaveTextContent("No price found");
    expect(screen.queryByText(/\$0\.00/)).toBeNull();
  });

  it("shows the credential type and estimated usage in the billing block", () => {
    detail.current = V2_LOG;
    openDrawer();
    const billing = section("Billing");
    expect(
      within(billing).getByText("Credential").parentElement,
    ).toHaveTextContent("Future AGI");
    expect(billing).toHaveTextContent(
      "Usage was estimated: the provider reported no token counts.",
    );
  });

  // This gateway records a request's generation id as its request id
  // (flusher.go), so the header has one copy action for both.
  it("copies the request reference, which is also its generation reference, with one button", async () => {
    const user = userEvent.setup();
    // user-event installs a clipboard stub on setup.
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    detail.current = V2_LOG;
    openDrawer();
    const copies = screen.getAllByRole("button", { name: /^copy reference/i });
    expect(copies).toHaveLength(1);
    await user.hover(copies[0]);
    expect(
      await screen.findByRole("tooltip", {
        name: "Copies the request reference, which is also its generation reference",
      }),
    ).toBeInTheDocument();
    await user.click(copies[0]);
    expect(writeText).toHaveBeenCalledWith("req-v2");
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith("Reference copied", {
        variant: "success",
      }),
    );
  });

  it("offers both references in one copy menu when the generation id differs", async () => {
    const user = userEvent.setup();
    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    detail.current = { ...V2_LOG, generation_id: "gen-77" };
    openDrawer();
    const copies = screen.getAllByRole("button", { name: /^copy reference/i });
    expect(copies).toHaveLength(1);
    await user.click(copies[0]);
    const menu = screen.getByRole("menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Request reference", "Generation reference"]);
    await user.click(
      within(menu).getByRole("menuitem", { name: "Generation reference" }),
    );
    expect(writeText).toHaveBeenCalledWith("gen-77");
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Generation reference copied",
        { variant: "success" },
      ),
    );
  });
});
