import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import OmegaConsoleLayout from "../OmegaConsoleLayout";
import { useOmegaConsoleChrome } from "../console-chrome";
import {
  PRODUCT,
  readLastProduct,
  writeLastProduct,
} from "../products";
import { ShellTestProviders, ensureWebStorage } from "./test-providers";

const accessState = vi.hoisted(() => ({
  orgLevel: 15,
  wsLevel: 8,
  currentWorkspaceId: "ws-1",
  currentWorkspaceRole: null,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "u1" }, logout: () => {} }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: accessState.orgLevel }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: accessState.wsLevel,
    currentWorkspaceId: accessState.currentWorkspaceId,
    currentWorkspaceRole: accessState.currentWorkspaceRole,
  }),
}));

// Stands in for lane console-frame's page: it reports the frame state the
// way the real page will, through the hook the shell hands it.
function FramePage({ shown }) {
  const { setFrameShown } = useOmegaConsoleChrome();
  useEffect(() => {
    setFrameShown(shown);
  }, [setFrameShown, shown]);
  return <div data-testid="frame-page" />;
}

FramePage.propTypes = { shown: PropTypes.bool.isRequired };

function Harness() {
  const [shown, setShown] = React.useState(false);
  return (
    <ShellTestProviders>
      <MemoryRouter initialEntries={["/dashboard/console"]}>
        <OmegaConsoleLayout>
          <FramePage shown={shown} />
          <button type="button" onClick={() => setShown((v) => !v)}>
            toggle frame
          </button>
        </OmegaConsoleLayout>
      </MemoryRouter>
    </ShellTestProviders>
  );
}

describe("useOmegaConsoleChrome", () => {
  beforeEach(() => {
    ensureWebStorage();
    localStorage.clear();
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "1" };
    accessState.orgLevel = 15;
    accessState.wsLevel = 8;
    accessState.currentWorkspaceRole = null;
  });

  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
  });

  it("hides the shell's switcher bar while the frame is shown", async () => {
    render(<Harness />);
    const layout = screen.getByTestId("omega-console-layout");
    expect(layout).toHaveAttribute("data-frame-shown", "false");
    expect(screen.getByTestId("omega-console-bar")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "toggle frame" }));
    expect(layout).toHaveAttribute("data-frame-shown", "true");
    expect(screen.queryByTestId("omega-console-bar")).toBeNull();
    // The page itself stays mounted; only the shell chrome goes away.
    expect(screen.getByTestId("frame-page")).toBeInTheDocument();

    // If the frame goes away again (refused, crashed), the way back returns.
    await userEvent.click(screen.getByRole("button", { name: "toggle frame" }));
    expect(screen.getByTestId("omega-console-bar")).toBeInTheDocument();
  });

  it("records Omega Console only once the frame is shown for an admitted allowed user", async () => {
    writeLastProduct("u1", PRODUCT.AI_GATEWAY);
    render(<Harness />);
    // Not persisted while frameShown is still false (connecting / failed / no workspace).
    expect(readLastProduct("u1")).toBe(PRODUCT.AI_GATEWAY);

    await userEvent.click(screen.getByRole("button", { name: "toggle frame" }));
    expect(readLastProduct("u1")).toBe(PRODUCT.OMEGA_CONSOLE);
  });

  it("never records Omega Console for a Viewer even if toggled", async () => {
    writeLastProduct("u1", PRODUCT.AI_GATEWAY);
    accessState.orgLevel = 1;
    accessState.wsLevel = 1;
    accessState.currentWorkspaceRole = "workspace_viewer";
    render(<Harness />);
    await userEvent.click(screen.getByRole("button", { name: "toggle frame" }));
    expect(readLastProduct("u1")).toBe(PRODUCT.AI_GATEWAY);
  });
});
