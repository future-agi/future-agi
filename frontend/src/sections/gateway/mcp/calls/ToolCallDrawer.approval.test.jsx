import React from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { demoToolCall, renderMcp } from "../testing/renderMcp";
import ToolCallDrawer from "./ToolCallDrawer";
import ToolCallCards from "./ToolCallCards";

vi.mock("../hooks/useMCPToolCallFeatures", () => ({
  useMCPToolCallFeatures: () => ({ explorer: true }),
}));
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({}),
}));
vi.mock("../hooks/useMCPToolCalls", () => ({ useMCPToolCall: () => ({}) }));

const HELD = "Held for approval - not run";
const AGENT_MESSAGE =
  "Approval is required. Ask an administrator to decide, poll the approval, then retry the identical call with io.futureagi/approval_id.";
const held = (approval) =>
  demoToolCall({
    tool: "mailgun__send_message",
    outcome: "denied",
    error_code: "approval_required",
    error_class: "approval_required",
    error_origin: "gateway",
    error_message: AGENT_MESSAGE,
    bytes_in: 127,
    bytes_out: 0,
    content_mode: "metadata",
    outcomes: {
      attempts: [
        { step: "gateway", code: "approval_required", result: "denied" },
      ],
      approval,
    },
  });

function openDrawer(call) {
  renderMcp(<ToolCallDrawer gatewayId="gw-1" call={call} onClose={vi.fn()} />);
  return within(screen.getByRole("dialog"));
}

const approvalId = "b0146c19-54ff-4a36-ad4b-12ddae4fb089";
const href = `/dashboard/gateway/mcp?tab=approvals&approval=${approvalId}`;

describe("held tool-call details", () => {
  it("names the held outcome and links to the encoded approval", () => {
    const drawer = openDrawer(
      held({ approval_id: approvalId, status: "pending" }),
    );
    expect(drawer.getByText(HELD)).toBeVisible();
    expect(
      drawer.getByRole("link", { name: "Review approval" }),
    ).toHaveAttribute("href", href);
  });

  it("does not link from the call's stored reference alone", () => {
    const drawer = openDrawer({ ...held(), approval_id: approvalId });
    expect(drawer.queryByRole("link", { name: "Review approval" })).toBeNull();
  });

  it("hides the agent message and refusal until developer details are opened", () => {
    const drawer = openDrawer(
      held({ approval_id: approvalId, status: "pending" }),
    );
    expect(
      drawer.queryByText(/poll the approval|io\.futureagi\/approval_id/),
    ).toBeNull();
    expect(drawer.queryByText("Denied (approval_required)")).toBeNull();
    const toggle = drawer.getByRole("button", { name: "Developer details" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(drawer.getByText(AGENT_MESSAGE)).toBeVisible();
    fireEvent.click(toggle);
    expect(drawer.queryByText(AGENT_MESSAGE)).toBeNull();
  });

  it("shows no approval link when the id is absent", () => {
    const drawer = openDrawer(held());
    expect(drawer.queryByRole("link", { name: /approval/i })).toBeNull();
  });

  it("shows no approval link when the id is malformed", () => {
    const drawer = openDrawer(held({ approval_id: "approval-fixture/01" }));
    expect(drawer.queryByRole("link", { name: "Review approval" })).toBeNull();
  });

  it("explains which payloads the request and result sizes measure", () => {
    const drawer = openDrawer(held());
    expect(drawer.getByText("Request size")).toBeVisible();
    expect(drawer.getByText("127 B")).toBeVisible();
    expect(
      drawer.getByText("Tool arguments as processed by the gateway."),
    ).toBeVisible();
    expect(drawer.getByText("Result size")).toBeVisible();
    expect(drawer.getByText("0 B")).toBeVisible();
    expect(drawer.getByText("Result from the tool, if any.")).toBeVisible();
  });

  it("offers the same held status and review link on the phone card", () => {
    const onOpen = vi.fn();
    renderMcp(
      <ToolCallCards
        rows={[held({ approval_id: approvalId, status: "pending" })]}
        formatTime={() => "10:00 AM"}
        onOpen={onOpen}
      />,
    );
    const card = within(screen.getByRole("listitem"));
    expect(card.getByText(HELD)).toBeVisible();
    const link = card.getByRole("link", { name: "Review approval" });
    expect(link).toHaveAttribute("href", href);
    fireEvent.click(link);
    expect(onOpen).not.toHaveBeenCalled();
  });
});
