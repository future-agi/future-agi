import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp, demoToolCall } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

// A denied tool call's drawer links to the setting that refused it, from the
// rule its message names; the message itself stays out of the drawer.
const { status } = vi.hoisted(() => ({ status: { current: {} } }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => status.current,
}));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

const BASE = "/dashboard/gateway/settings";

beforeEach(() => {
  status.current = {
    data: { enabled: true, features: { tool_call_explorer: true } },
  };
});

function open(overrides) {
  renderMcp(
    <ToolCallDrawer
      gatewayId="gw-1"
      call={demoToolCall({ outcome: "denied", is_error: true, ...overrides })}
      onClose={() => {}}
    />,
  );
  return screen.queryByTestId("refusal-settings-link");
}

describe("refusal settings link in the tool-call drawer", () => {
  it("opens the access rule the message names, with its virtual server", () => {
    const link = open({
      error_code: "tool_denied",
      denied_by: "policy",
      virtual_server_id: "vs_X",
      error_message:
        'Tool "srv__echo" was refused: the virtual server access rule (access.rules[1]) blocks it. An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by using Edit or Remove on rule #2 of this virtual server under MCP access rules, or give the caller access to another virtual server that serves this tool in Gateway > MCP > Virtual servers.',
    });
    expect(link.getAttribute("href")).toBe(
      `${BASE}?tab=deny-rules&rule=access.rules%5B1%5D&vs=vs_X`,
    );
    expect(screen.queryByText(/blocks it/)).toBeNull();
  });

  it("opens the access default", () => {
    const link = open({
      error_code: "tool_denied",
      denied_by: "policy",
      error_message:
        'Tool "srv__echo" was refused: the organization\'s MCP access default (access.default) is Deny. An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by changing Default access under MCP access default to Allow, which opens every organization server to every key bound to no virtual server. To allow it more narrowly, in Gateway > MCP > Virtual servers turn on Organization default for a virtual server that serves this tool, or add this key under Who can use it on one (that limits the server to the keys named there).',
    });
    expect(link.getAttribute("href")).toBe(
      `${BASE}?tab=deny-rules&rule=access.default`,
    );
  });

  it("opens the run guard limit for a run guard refusal", () => {
    const link = open({
      error_code: "agent_envelope_exceeded",
      denied_by: "run_guard",
    });
    expect(link.getAttribute("href")).toBe(
      `${BASE}?tab=run-guard&limit=max_calls`,
    );
  });

  it("offers no link for a rule that is not on the settings page", () => {
    expect(
      open({
        error_code: "tool_denied",
        denied_by: "policy",
        error_message: "this key's list (key.mcp_denied_tools) blocks it",
      }),
    ).toBeNull();
  });

  it("offers no link for a budget refusal", () => {
    expect(
      open({ error_code: "tool_budget_exhausted", denied_by: "budget" }),
    ).toBeNull();
  });
});
