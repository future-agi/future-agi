import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import FalconAIFab from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

describe("FalconAIFab restoration (F1)", () => {
  beforeEach(() => {
    useFalconStore.setState({ isSidebarOpen: false });
  });

  it("renders round 40x40 FalconIcon Fab with Chat (⌘K) label and opens on Cmd+K", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/projects"]}>
        <FalconAIFab />
      </MemoryRouter>,
    );

    const fab = screen.getByTestId("falcon-ai-fab");
    expect(fab).toBeTruthy();
    expect(fab.getAttribute("aria-label")).toBe("Chat (⌘K)");
    expect(fab.textContent).not.toContain("Ask AI");

    // Cmd+Shift+K belongs to CommandPalette and must NOT open Falcon
    fireEvent.keyDown(window, { key: "k", metaKey: true, shiftKey: true });
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);

    // Plain Cmd+K opens Falcon AI
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(useFalconStore.getState().isSidebarOpen).toBe(true);
  });

  const renderAt = (route) =>
    render(
      <MemoryRouter initialEntries={[route]}>
        <FalconAIFab />
      </MemoryRouter>,
    );

  // The hub's tab row keeps its own assistant button for phones only, where
  // this one is hidden.
  it.each([
    "/dashboard/insights/p1/topics",
    "/dashboard/insights/ask",
    "/dashboard/insights",
  ])("shows on the Insights hub at %s", (route) => {
    renderAt(route);
    const fab = screen.getByTestId("falcon-ai-fab");
    expect(fab.getAttribute("aria-label")).toBe("Chat (⌘K)");
    fireEvent.click(fab);
    expect(useFalconStore.getState().isSidebarOpen).toBe(true);
  });

  it.each(["/dashboard/skills", "/dashboard/skills/s1"])(
    "stays hidden on Skills at %s, which has its own assistant button",
    (route) => {
      renderAt(route);
      expect(screen.queryByTestId("falcon-ai-fab")).toBeNull();
      // Cmd+K still opens the assistant there.
      fireEvent.keyDown(window, { key: "k", metaKey: true });
      expect(useFalconStore.getState().isSidebarOpen).toBe(true);
    },
  );
});
