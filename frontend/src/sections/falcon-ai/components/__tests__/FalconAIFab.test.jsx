import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import FalconAIFab from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";
import {
  appPaletteOwnsCommandShortcut,
  registerPaletteHost,
} from "src/sections/common/CommandPalette/shortcutOwner";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";

const capability = { allowed: false, isLoading: false, isError: false };
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => capability,
}));

vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));

function Location() {
  return <p data-testid="location">{useLocation().pathname}</p>;
}

function renderFab(path = "/dashboard/gateway/overview") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <FalconAIFab />
      <Routes>
        <Route path="*" element={<Location />} />
      </Routes>
    </MemoryRouter>,
  );
}

// Sent through fireEvent so React applies what the key starts (a route
// change) before the test reads the page.
function pressCmdK(init = { metaKey: true }) {
  const event = new KeyboardEvent("keydown", {
    key: "k",
    ...init,
    bubbles: true,
    cancelable: true,
  });
  fireEvent(window, event);
  return event;
}

const button = () => screen.queryByRole("button", { name: "Ask AI assistant" });
const cleanups = [];

describe("FalconAIFab (the Falcon AI launcher)", () => {
  beforeEach(() => {
    capability.allowed = false;
    capability.isLoading = false;
    capability.isError = false;
    useFalconStore.setState({ isSidebarOpen: false });
    useShortcutStore.getState().setPaletteOpen(false);
  });
  afterEach(() => {
    cleanups.splice(0).forEach((off) => off());
    useShortcutStore.getState().setPaletteOpen(false);
  });

  it("is shown when falcon_ai is not allowed; a click opens the Falcon AI page", () => {
    renderFab();
    expect(button()).toBeInTheDocument();
    // Plain words: the button is named for what it does, not by product.
    expect(button()).toHaveAttribute("aria-label", "Ask AI assistant");
    expect(screen.queryByRole("button", { name: /Falcon/ })).toBeNull();
    fireEvent.click(button());
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
  });

  it.each([
    ["Cmd+K", { metaKey: true }],
    ["Ctrl+K", { ctrlKey: true }],
  ])(
    "%s does not open the Falcon AI page when falcon_ai is not allowed",
    (_, init) => {
      renderFab();
      const event = pressCmdK(init);
      expect(event.defaultPrevented).toBe(false);
      expect(useFalconStore.getState().isSidebarOpen).toBe(false);
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/gateway/overview",
      );
    },
  );

  it("is shown while capabilities load or fail, and opens the page", () => {
    capability.isLoading = true;
    const { unmount } = renderFab();
    expect(button()).toBeInTheDocument();
    unmount();
    capability.isLoading = false;
    capability.isError = true;
    renderFab();
    expect(button()).toBeInTheDocument();
    fireEvent.click(button());
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/falcon-ai",
    );
  });

  it("shows the launcher when falcon_ai is allowed, and Cmd+K leaves it closed", () => {
    capability.allowed = true;
    renderFab();
    expect(
      screen.getByRole("button", { name: "Ask AI assistant" }),
    ).toBeInTheDocument();
    const event = pressCmdK();
    expect(event.defaultPrevented).toBe(false);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
  });

  it("opens the sidebar on click when allowed", () => {
    capability.allowed = true;
    renderFab();
    fireEvent.click(screen.getByRole("button", { name: "Ask AI assistant" }));
    expect(useFalconStore.getState().isSidebarOpen).toBe(true);
  });

  it("names no shortcut: Cmd/Ctrl+K belongs to the command palette", () => {
    renderFab();
    expect(button()).not.toHaveAttribute("aria-keyshortcuts");
  });

  it.each([
    ["allowed", true],
    ["not allowed", false],
  ])(
    "leaves Cmd/Ctrl+K to a mounted command palette where falcon_ai is %s",
    (_, allowed) => {
      capability.allowed = allowed;
      cleanups.push(registerPaletteHost("dashboard"));
      renderFab();
      expect(appPaletteOwnsCommandShortcut()).toBe(true);
      const event = pressCmdK({ ctrlKey: true });
      expect(event.defaultPrevented).toBe(false);
      expect(useFalconStore.getState().isSidebarOpen).toBe(false);
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/gateway/overview",
      );
    },
  );

  // With the palette open the key is the palette's: the launcher neither
  // brings the assistant up nor leaves for the Falcon AI page.
  it.each([
    ["Cmd+K", { metaKey: true }],
    ["Ctrl+K", { ctrlKey: true }],
  ])("%s with the palette open does not touch the assistant", (_, init) => {
    renderFab();
    useShortcutStore.getState().setPaletteOpen(true);
    const event = pressCmdK(init);
    expect(event.defaultPrevented).toBe(false);
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/gateway/overview",
    );
  });

  it("leaves Cmd/Ctrl+Shift+P to the palette", () => {
    capability.allowed = true;
    renderFab();
    const event = pressCmdK({ metaKey: true, shiftKey: true, key: "P" });
    expect(event.defaultPrevented).toBe(false);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
  });

  it("is hidden on the Falcon AI page and while the sidebar is open", () => {
    const { unmount } = renderFab("/dashboard/falcon-ai");
    expect(button()).toBeNull();
    unmount();
    capability.allowed = true;
    useFalconStore.setState({ isSidebarOpen: true });
    renderFab();
    expect(button()).toBeNull();
  });
});
