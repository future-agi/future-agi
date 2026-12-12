import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";

const reveal = {
  name: "prod-backend",
  secret: "fa-test",
  gatewayKeyId: "k1",
  allowedModels: [],
  allowedProviders: [],
  notes: [
    { severity: "info", text: "Update your apps to use the new key." },
    { severity: "info", text: "The old key is marked as revoked." },
    { severity: "info", text: "The gateway acknowledged the revocation." },
    { severity: "warning", text: "Check the new key's expiry." },
  ],
};

describe("OneTimeKeyReveal rotation notes", () => {
  it("shows one callout that leads with the warning", () => {
    render(<OneTimeKeyReveal reveal={reveal} onDone={vi.fn()} />);
    const dialog = screen.getByRole("dialog", { name: "Copy your new key" });
    const alerts = dialog.querySelectorAll(".MuiAlert-root");
    expect(alerts).toHaveLength(1);
    expect(alerts[0].className).toMatch(/Warning/);
    const lines = [...alerts[0].querySelectorAll("p")].map(
      (p) => p.textContent,
    );
    expect(lines).toEqual([
      "Check the new key's expiry.",
      "Update your apps to use the new key. The old key is marked as revoked. The gateway acknowledged the revocation.",
    ]);
  });

  it("uses an info callout when nothing needs checking", () => {
    render(
      <OneTimeKeyReveal
        reveal={{ ...reveal, notes: reveal.notes.slice(0, 2) }}
        onDone={vi.fn()}
      />,
    );
    const alerts = document.querySelectorAll(".MuiAlert-root");
    expect(alerts).toHaveLength(1);
    expect(alerts[0].className).toMatch(/Info/);
  });
});
