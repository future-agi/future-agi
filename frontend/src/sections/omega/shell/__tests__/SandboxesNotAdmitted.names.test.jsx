import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ShellTestProviders } from "./test-providers";
import OmegaNotEnabledPage from "../OmegaNotEnabledPage";
import { SandboxesNotAdmitted } from "../SandboxesNotAdmitted";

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

const ROLES = ["Owner", "Admin"];
// Commands and config keys an admin types, which may keep the internal name.
const TYPED =
  /omega_rollout[.\w]*|\/omega\/api|omega\.enabled|VITE_OMEGA_CONSOLE/g;

const PAGES = {
  "not turned on": () => <OmegaNotEnabledPage />,
  "not admitted": () => (
    <SandboxesNotAdmitted adminRoles={["Owner", "Admin"]} />
  ),
};

function renderPage(name) {
  return render(<ShellTestProviders>{PAGES[name]()}</ShellTestProviders>);
}

function outsideAdminBlock(container) {
  const clone = container.cloneNode(true);
  clone
    .querySelectorAll('[data-testid="feature-off-admin-details"]')
    .forEach((n) => n.remove());
  return clone.textContent;
}

describe.each(Object.keys(PAGES))("Sandboxes page, %s", (name) => {
  it("sets the browser tab title to Sandboxes", async () => {
    auth.role = "Member";
    renderPage(name);
    await waitFor(() => expect(document.title).toBe("Sandboxes"));
  });

  it.each(["Member", ...ROLES])(
    "keeps internal names out of the %s's visible copy",
    (role) => {
      auth.role = role;
      const { container } = renderPage(name);
      expect(outsideAdminBlock(container)).not.toMatch(/omega/i);
    },
  );

  it.each(ROLES)(
    "keeps internal names in the %s's admin block to typed commands",
    (role) => {
      auth.role = role;
      renderPage(name);
      fireEvent.click(screen.getByRole("button", { name: "For admins" }));
      const details = screen.getByTestId("feature-off-admin-details");
      expect(details.textContent.replace(TYPED, "")).not.toMatch(/omega/i);
      expect(details).toHaveTextContent(
        "manage.py omega_rollout allow sandboxes",
      );
    },
  );
});

describe("Sandboxes not admitted, a member", () => {
  beforeEach(() => {
    auth.role = "Member";
  });

  it("shows no setup steps and no admin block", () => {
    const { container } = renderPage("not admitted");
    expect(screen.queryByRole("button", { name: "For admins" })).toBeNull();
    expect(container.textContent).not.toMatch(
      /VITE_|helm|compose|manage\.py|omega_rollout|restart/i,
    );
  });
});
