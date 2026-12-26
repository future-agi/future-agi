import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp, demoToolCall } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

// A denied tool call's drawer says why in plain words, from its code and the
// layer that refused it (denied_by), and names that layer: "Refused by" "Run
// guard". A call the gateway did not deny shows neither.

const { status } = vi.hoisted(() => ({ status: { current: {} } }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

beforeEach(() => {
  status.current = {
    data: { enabled: true, features: { tool_call_explorer: true } },
  };
});

const FAKE_SECRET = "sk-live-FAKE0000000000000000secret";

const DENIED = {
  outcome: "denied",
  is_error: true,
  error_class: "denied",
  error_origin: "gateway",
  error_code: "agent_run_stopped",
  error_message: "",
  denied_by: "run_guard",
  content_mode: "metadata",
};

function mount(overrides) {
  renderMcp(
    <ToolCallDrawer
      gatewayId="gw-1"
      call={demoToolCall(overrides)}
      onClose={() => {}}
    />,
  );
}

// The value beside a label in the drawer's key-value lists.
function row(label) {
  const term = [...document.querySelectorAll("dt")].find(
    (dt) => dt.textContent === label,
  );
  return term ? term.nextElementSibling.textContent : null;
}

const refusedBy = () =>
  row("Refused by") ??
  (document.body.textContent.match(/Refused by:?\s*(Run guard)/) || [])[1] ??
  null;

describe("a denied tool call's drawer", () => {
  it("gives the plain-language reason", () => {
    mount(DENIED);
    expect(
      screen.getByText(
        "This agent run was stopped, so the call was refused. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. Or the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope).",
      ),
    ).toBeInTheDocument();
  });

  it("names the layer that refused it", () => {
    mount(DENIED);
    expect(refusedBy()).toBe("Run guard");
  });

  it("reads the layer's reason when the code has no sentence", () => {
    mount({ ...DENIED, error_code: "some_new_code" });
    expect(
      screen.getByText("The run guard refused this call."),
    ).toBeInTheDocument();
    expect(refusedBy()).toBe("Run guard");
  });

  it("never builds the reason from the denial message", () => {
    mount({
      ...DENIED,
      error_code: "",
      denied_by: "",
      error_message: `Bearer ${FAKE_SECRET}`,
    });
    expect(
      screen.getByText("The gateway refused this call."),
    ).toBeInTheDocument();
  });

  it("shows no reason or layer for a call that was not denied", () => {
    mount({ outcome: "success" });
    expect(screen.queryByText(/Refused by/)).toBeNull();
    expect(screen.queryByText("The gateway refused this call.")).toBeNull();
  });
});
