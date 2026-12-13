import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";

import { renderPage } from "../../__tests__/helpers";
import { catalogEntry } from "../../catalog";
import { RuleCell } from "../RuleCells";
import RuleDrawer from "../RuleDrawer";
import StoredRuleDrawer from "../StoredRuleDrawer";

describe("RuleCell (G24c words, A6)", () => {
  it("does not print the catalog id, and leaves Copy reference to the drawer", () => {
    render(
      <RuleCell data={{ label: "PII detection", ruleName: "pii-detection" }} />,
    );
    expect(screen.getByText("PII detection")).toBeInTheDocument();
    expect(screen.queryByText("pii-detection")).toBeNull();
    expect(screen.queryByRole("button", { name: "Copy reference" })).toBeNull();
  });

  it.each([false, true])(
    "copies the exact reference without printing it (saved-only drawer: %s)",
    async (storedOnly) => {
      const row = {
        id: "pii-detection",
        label: "PII detection",
        ruleName: "pii-detector",
        check: {},
        accuracy: null,
      };
      const meta = catalogEntry(row.id);
      const onClose = vi.fn();
      const onRemove = vi.fn();
      const onTurnOff = vi.fn();
      const onSave = vi.fn();
      const writeText = vi.fn().mockResolvedValue(undefined);
      const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
      Object.defineProperty(navigator, "clipboard", {
        value: { writeText },
        configurable: true,
      });
      try {
        const props = {
          open: true,
          row,
          meta,
          onClose,
          onRemove,
          canEdit: false,
        };
        renderPage(
          storedOnly ? (
            <StoredRuleDrawer {...props} enforced onTurnOff={onTurnOff} />
          ) : (
            <RuleDrawer {...props} onSave={onSave} />
          ),
        );
        const dialog = await screen.findByRole("dialog", { name: row.label });
        expect(dialog).not.toHaveTextContent(row.ruleName);
        const copy = within(dialog).getByRole("button", {
          name: "Copy reference",
        });
        fireEvent.click(copy);
        expect(writeText).toHaveBeenCalledWith(row.ruleName);
        await within(dialog).findByText("Copied");
        expect(onClose).not.toHaveBeenCalled();
        expect(onRemove).not.toHaveBeenCalled();
        expect(onSave).not.toHaveBeenCalled();
        expect(onTurnOff).not.toHaveBeenCalled();
      } finally {
        if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
        else Reflect.deleteProperty(navigator, "clipboard");
      }
    },
  );
});
