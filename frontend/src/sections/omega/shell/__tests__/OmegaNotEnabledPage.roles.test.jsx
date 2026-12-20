import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ShellTestProviders } from "./test-providers";
import OmegaNotEnabledPage from "../OmegaNotEnabledPage";

const auth = vi.hoisted(() => ({ role: null }));
vi.mock("src/auth/hooks", () => ({
  useSafeAuthContext: () => ({
    authenticated: true,
    user: { organization_role: auth.role },
  }),
  useAuthContext: () => ({
    authenticated: true,
    user: { organization_role: auth.role },
  }),
}));

const ONE_LINER = "Ask a workspace admin to turn this on";

function renderPage() {
  return render(
    <ShellTestProviders>
      <OmegaNotEnabledPage />
    </ShellTestProviders>,
  );
}

// Page text with the For admins block removed.
function textOutsideAdminBlock(container) {
  const clone = container.cloneNode(true);
  clone
    .querySelectorAll('[data-testid="feature-off-admin-details"]')
    .forEach((n) => n.remove());
  return clone.textContent;
}

describe("sandboxes off page naming", () => {
  beforeEach(() => {
    auth.role = "Member";
  });

  it("titles the page Sandboxes in the heading and the browser tab", async () => {
    renderPage();
    expect(
      screen.getByRole("heading", { level: 1, name: "Sandboxes" }),
    ).toBeInTheDocument();
    await waitFor(() => expect(document.title).toBe("Sandboxes"));
  });
});

describe("sandboxes off page by role", () => {
  it("shows a member one line and no admin steps", () => {
    auth.role = "Member";
    const { container } = renderPage();
    expect(screen.getByText(ONE_LINER)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "For admins" })).toBeNull();
    expect(container.textContent).not.toMatch(
      /VITE_|helm|compose|manage\.py|omega_rollout|restart/i,
    );
  });

  it.each(["Admin", "Owner"])("shows the %s the For admins block", (role) => {
    auth.role = role;
    renderPage();
    const toggle = screen.getByRole("button", { name: "For admins" });
    fireEvent.click(toggle);
    expect(screen.getByTestId("feature-off-admin-details")).toHaveTextContent(
      /restart the frontend/i,
    );
    expect(screen.queryByText(ONE_LINER)).toBeNull();
  });

  it("treats a viewer with no role as a member", () => {
    auth.role = undefined;
    renderPage();
    expect(screen.getByText(ONE_LINER)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "For admins" })).toBeNull();
  });
});

describe("sandboxes off page copy", () => {
  it.each(["Member", "Admin", "Owner"])(
    "keeps internal names out of the %s's visible copy",
    (role) => {
      auth.role = role;
      const { container } = renderPage();
      expect(textOutsideAdminBlock(container)).not.toMatch(/omega/i);
    },
  );
});
