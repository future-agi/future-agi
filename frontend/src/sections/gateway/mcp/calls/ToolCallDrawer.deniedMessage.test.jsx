import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp, demoToolCall } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

// A denied tool call's Error section gives the plain-language Reason only;
// the free-form denial message is left out. Other failures keep it.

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

const MESSAGE = "policy rule tools-deny-list matched delete_repo";

function mount(overrides) {
  renderMcp(
    <ToolCallDrawer
      gatewayId="gw-1"
      call={demoToolCall(overrides)}
      onClose={() => {}}
    />,
  );
}

const labels = () =>
  [...document.querySelectorAll("dt")].map((dt) => dt.textContent);

describe("the Error section's message", () => {
  it("is left out for a denied call", () => {
    mount({
      outcome: "denied",
      is_error: true,
      error_class: "denied",
      error_origin: "gateway",
      error_code: "policy_denied",
      error_message: MESSAGE,
      denied_by: "policy",
    });
    expect(screen.queryByText(MESSAGE)).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain(MESSAGE);
    expect(labels()).not.toContain("Message");
    expect(labels()).toContain("Reason");
  });

  it("still shows for a call that failed upstream", () => {
    mount({
      outcome: "error",
      is_error: true,
      error_class: "upstream",
      error_origin: "upstream",
      error_code: "upstream_timeout",
      error_message: MESSAGE,
      denied_by: "",
    });
    expect(screen.getByText(MESSAGE)).toBeInTheDocument();
    expect(labels()).toContain("Message");
  });
});
