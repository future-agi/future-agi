import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";

import { renderMcp } from "./testing/renderMcp";
import TurnOffMCPDialog from "./TurnOffMCPDialog";

// D4: "<Verb> <thing>?" title, one consequence line, a bordered Cancel on
// the left, the red verb action on the right, and an X that closes.
function mount(props = {}) {
  renderMcp(
    <TurnOffMCPDialog open onCancel={vi.fn()} onConfirm={vi.fn()} {...props} />,
  );
  return screen.getByRole("dialog");
}

describe("Turn off MCP confirm (D4)", () => {
  it("says the consequence in one sentence", () => {
    const dialog = mount();
    expect(dialog).toHaveAccessibleName("Turn off MCP?");
    const body = within(dialog).getByText(/lose their tools/);
    const sentences = body.textContent.trim().split(/(?<=[.?!])\s+/);
    expect(sentences).toHaveLength(1);
  });

  it("says servers, credentials and virtual servers are kept", () => {
    const dialog = mount();
    expect(dialog).toHaveAccessibleDescription(
      /servers, credentials and virtual servers are kept\.$/i,
    );
  });

  it("puts a bordered Cancel left of the red Turn off MCP button", () => {
    const dialog = mount();
    const cancel = within(dialog).getByRole("button", { name: "Cancel" });
    const confirm = within(dialog).getByRole("button", {
      name: "Turn off MCP",
    });
    expect(cancel.className).toMatch(/MuiButton-outlined/);
    expect(confirm.className).toMatch(/MuiButton-contained/);
    expect(
      cancel.compareDocumentPosition(confirm) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(within(dialog).getByRole("button", { name: "Close" })).toBeVisible();
  });

  it("keeps the verb on the red button with a spinner while it saves", () => {
    const dialog = mount({ pending: true });
    const confirm = within(dialog).getByRole("button", {
      name: "Turn off MCP",
    });
    expect(confirm).toBeDisabled();
    expect(within(confirm).getByRole("progressbar")).toBeInTheDocument();
  });
});
