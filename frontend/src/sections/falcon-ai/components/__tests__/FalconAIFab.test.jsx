import React from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi, beforeEach } from "vitest";
import FalconAIFab from "../FalconAIFab";

const toggleSidebar = vi.fn();

vi.mock("../../store/useFalconStore", () => ({
  default: (selector) =>
    selector({
      isSidebarOpen: false,
      toggleSidebar,
    }),
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

describe("FalconAIFab launcher", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("exposes accessible name 'Chat (⌘K)', opens Falcon on click, and handles Cmd/Ctrl+K", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/projects"]}>
        <FalconAIFab />
      </MemoryRouter>,
    );

    const launcher = screen.getByRole("button", { name: "Chat (⌘K)" });
    expect(launcher).toBeInTheDocument();

    fireEvent.click(launcher);
    expect(toggleSidebar).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(toggleSidebar).toHaveBeenCalledTimes(2);

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(toggleSidebar).toHaveBeenCalledTimes(3);
  });
});
