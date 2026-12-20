import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";

// After a rotation the reveal carried four notes, each its own paragraph in
// the callout: on a phone that was about 290 px of stacked text between the
// secret and Done. The callout is now compact: the line that needs action,
// then the rest as one short paragraph in the smaller meta size.

const notes = [
  { severity: "info", text: "Update your apps to use the new key." },
  { severity: "info", text: "The old key is marked as revoked." },
  { severity: "info", text: "The gateway acknowledged the revocation." },
  { severity: "warning", text: "Check the new key's expiry." },
];
const reveal = {
  name: "prod-backend",
  secret: "fa-test",
  gatewayKeyId: "k1",
  allowedModels: [],
  allowedProviders: [],
  notes,
};

describe("OneTimeKeyReveal rotation callout", () => {
  it("is one compact callout: the action line, then one paragraph for the rest", () => {
    render(<OneTimeKeyReveal reveal={reveal} onDone={vi.fn()} />);
    const dialog = screen.getByRole("dialog", { name: "Copy your new key" });
    const alerts = dialog.querySelectorAll(".MuiAlert-root");
    expect(alerts).toHaveLength(1);
    const blocks = [...alerts[0].querySelectorAll("p")];
    expect(blocks).toHaveLength(2);
    expect(blocks[0].textContent).toBe("Check the new key's expiry.");
    expect(blocks[1].textContent).toBe(
      "Update your apps to use the new key. The old key is marked as revoked. The gateway acknowledged the revocation.",
    );
    // Every sentence is still its own exact text.
    for (const note of notes) {
      expect(
        within(alerts[0]).getByText(note.text, { exact: true }),
      ).toBeTruthy();
    }
  });

  it("shows a single note as the one line", () => {
    render(
      <OneTimeKeyReveal
        reveal={{ ...reveal, notes: notes.slice(0, 1) }}
        onDone={vi.fn()}
      />,
    );
    const alert = document.querySelector(".MuiAlert-root");
    const blocks = [...alert.querySelectorAll("p")];
    expect(blocks.map((p) => p.textContent)).toEqual([
      "Update your apps to use the new key.",
    ]);
  });
});
