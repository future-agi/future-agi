import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import OmegaConsoleLayout from "../OmegaConsoleLayout";
import { ShellTestProviders, ensureWebStorage } from "./test-providers";

// One object for every render, as the real context gives.
const auth = vi.hoisted(() => ({
  user: {
    id: "u1",
    org_2fa_required: true,
    org_2fa_grace_ends_at: new Date(Date.now() + 5 * 86400000).toISOString(),
  },
  logout: () => {},
}));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

// The page is as tall as the window and never scrolls. A notice outside that
// box pushed the Console down by its own height, and Send off the screen.
describe("a notice above the Console", () => {
  beforeEach(() => {
    ensureWebStorage();
    sessionStorage.clear();
  });

  it("stands in the window's column and keeps its height; the Console gets the rest", () => {
    render(
      <ShellTestProviders>
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <OmegaConsoleLayout>
            <div />
          </OmegaConsoleLayout>
        </MemoryRouter>
      </ShellTestProviders>,
    );
    const column = screen.getByTestId("omega-console-layout");
    const notice = screen
      .getByRole("button", { name: "Set up 2FA now" })
      .closest('[role="alert"]');
    expect(notice.parentElement).toBe(column);
    expect(notice).toHaveStyle({ flexShrink: "0" });
    expect(screen.getByRole("main")).toHaveStyle({ minHeight: "0" });
  });
});
