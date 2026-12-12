import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp, demoToolCall } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";

// A paused run's refused call is recorded with the class approval_required,
// but the refusal created no approval. Its drawer gives the reason in words
// and does not show that class beside it.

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

const PAUSED = {
  outcome: "denied",
  is_error: true,
  error_class: "approval_required",
  error_origin: "gateway",
  error_code: "agent_run_paused",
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

function row(label) {
  const term = [...document.querySelectorAll("dt")].find(
    (dt) => dt.textContent === label,
  );
  return term ? term.nextElementSibling.textContent : null;
}

describe("a paused run's refused call in the drawer", () => {
  it("says the refusal created no approval", () => {
    mount(PAUSED);
    expect(row("Reason")).toContain("This refusal didn't create an approval");
  });

  it("does not show the approval_required class beside that reason", () => {
    mount(PAUSED);
    expect(row("Class")).toBeNull();
    expect(document.body.textContent).not.toContain("approval_required");
  });

  it("still shows the code", () => {
    mount(PAUSED);
    expect(row("Code")).toBe("agent_run_paused");
  });

  it("offers no approval link", () => {
    mount(PAUSED);
    expect(
      screen.queryByRole("link", { name: /approval/i }),
    ).not.toBeInTheDocument();
  });

  it("keeps the class for other refused calls", () => {
    mount({
      ...PAUSED,
      error_code: "agent_envelope_exceeded",
      error_class: "budget",
    });
    expect(row("Class")).toBe("budget");
  });
});
