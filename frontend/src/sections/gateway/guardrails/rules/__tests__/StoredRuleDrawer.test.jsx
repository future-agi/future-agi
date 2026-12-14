import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import StoredRuleDrawer from "../StoredRuleDrawer";

const renderDrawer = (row) =>
  render(
    <StoredRuleDrawer
      open
      row={{
        id: "pii-detection",
        label: "PII detection",
        enabled: true,
        check: {},
        ...row,
      }}
      meta={{}}
      canEdit
      enforced
      onClose={() => {}}
      onTurnOff={vi.fn()}
      onRemove={vi.fn()}
    />,
  );

// A6: the drawer names the action as the list and the Action select do,
// never by the stored value.
describe("a saved-only check's drawer names its action in words", () => {
  it.each([
    ["block", "Block"],
    ["warn", "Warn"],
    ["mask", "Mask"],
    ["log", "Log"],
  ])("reads a stored %s action as %s", async (stored, name) => {
    renderDrawer({ action: stored });
    const dialog = await screen.findByRole("dialog", { name: "PII detection" });
    expect(dialog).toHaveTextContent(`Action: ${name}`);
    expect(dialog).not.toHaveTextContent(`Action: ${stored}`);
  });
});
