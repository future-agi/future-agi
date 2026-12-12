import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi, beforeEach } from "vitest";
import FalconAIFab from "../FalconAIFab";

const mockState = vi.hoisted(() => ({
  falconAllowed: false,
  isSidebarOpen: false,
  toggleSidebar: vi.fn(),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: mockState.falconAllowed }),
}));

vi.mock("../../store/useFalconStore", () => ({
  default: (selector) =>
    selector({
      isSidebarOpen: mockState.isSidebarOpen,
      toggleSidebar: mockState.toggleSidebar,
    }),
}));

const theme = createTheme();

function renderFab(path = "/dashboard/gateway") {
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[path]}>
        <FalconAIFab />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

describe("FalconAIFab", () => {
  beforeEach(() => {
    mockState.falconAllowed = false;
    mockState.isSidebarOpen = false;
    mockState.toggleSidebar.mockReset();
  });

  it("hides FAB and does not hijack Cmd/Ctrl+K when Falcon AI is unlicensed", () => {
    renderFab("/dashboard/gateway");
    expect(document.querySelector(".MuiFab-root")).toBeNull();

    const keyEvent = new KeyboardEvent("keydown", {
      key: "k",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(keyEvent);
    expect(keyEvent.defaultPrevented).toBe(false);
    expect(mockState.toggleSidebar).not.toHaveBeenCalled();
  });

  it("shows FAB, exposes accessible name 'Chat (⌘K)', opens on click, and handles Cmd/Ctrl+K when licensed", () => {
    mockState.falconAllowed = true;
    renderFab("/dashboard/projects");
    const launcher = screen.getByRole("button", { name: "Chat (⌘K)" });
    expect(launcher).toBeInTheDocument();

    fireEvent.click(launcher);
    expect(mockState.toggleSidebar).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(mockState.toggleSidebar).toHaveBeenCalledTimes(2);

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(mockState.toggleSidebar).toHaveBeenCalledTimes(3);
  });

  it("hides FAB when sidebar is open even if licensed", () => {
    mockState.falconAllowed = true;
    mockState.isSidebarOpen = true;
    renderFab("/dashboard/gateway");
    expect(document.querySelector(".MuiFab-root")).toBeNull();
  });
});
