import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import FalconAIFab from "../FalconAIFab";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

vi.mock("../../store/useFalconStore", () => ({
  default: (selector) =>
    selector({
      isSidebarOpen: false,
      toggleSidebar: vi.fn(),
    }),
}));

vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));

vi.mock("src/components/falcon-icon", () => ({
  default: () => <span data-testid="falcon-icon" />,
}));

describe("FalconAIFab placement", () => {
  it("positions the FAB in the lower-right corner (bottom: 16px) clear of page footer buttons", () => {
    render(
      <MemoryRouter initialEntries={["/dashboard/evaluations/123"]}>
        <FalconAIFab />
      </MemoryRouter>,
    );

    const button = screen.getByRole("button");
    const styles = window.getComputedStyle(button);
    expect(styles.position).toBe("fixed");
    expect(styles.bottom).toBe("16px");
    expect(styles.right).toBe("16px");
  });
});
