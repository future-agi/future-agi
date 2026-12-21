import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, fireEvent } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const toggleSidebar = vi.fn();

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/hooks/use-drawer-stack", () => ({
  useHasOpenDrawer: () => false,
}));
vi.mock("../../store/useFalconStore", () => ({
  default: (selector) =>
    selector({ isSidebarOpen: false, toggleSidebar }),
}));

import FalconAIFab from "../FalconAIFab";

describe("FalconAIFab Cmd/Ctrl+K shortcut", () => {
  beforeEach(() => {
    toggleSidebar.mockClear();
  });

  it("opens Falcon AI when focus is outside editable fields", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/projects"]}>
        <FalconAIFab />
      </MemoryRouter>,
    );
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(toggleSidebar).toHaveBeenCalledTimes(1);
  });

  it("leaves Cmd/Ctrl+K to text inputs, textareas, contenteditable, and Monaco editors", () => {
    const { container } = render(
      <MemoryRouter initialEntries={["/dashboard/projects"]}>
        <div>
          <FalconAIFab />
          <input data-testid="txt-input" />
          <textarea data-testid="txt-area" />
          <div
            data-testid="ce-div"
            contentEditable="true"
            suppressContentEditableWarning
          />
          <div className="monaco-editor">
            <div data-testid="monaco-inner" tabIndex={0} />
          </div>
        </div>
      </MemoryRouter>,
    );

    const targets = [
      container.querySelector("[data-testid=\"txt-input\"]"),
      container.querySelector("[data-testid=\"txt-area\"]"),
      container.querySelector("[data-testid=\"ce-div\"]"),
      container.querySelector("[data-testid=\"monaco-inner\"]"),
    ];

    for (const el of targets) {
      el.focus();
      const evt = new KeyboardEvent("keydown", {
        key: "k",
        metaKey: true,
        bubbles: true,
        cancelable: true,
      });
      el.dispatchEvent(evt);
      expect(evt.defaultPrevented).toBe(false);
    }
    expect(toggleSidebar).not.toHaveBeenCalled();
  });
});
