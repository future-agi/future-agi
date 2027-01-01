import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen } from "@testing-library/react";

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

import { FAB_CLEARANCE_PB } from "src/sections/common/ux/useFabGutter";
import FalconAIFab from "../FalconAIFab";

const theme = createTheme();

describe("FalconAIFab clearance and phone visibility (OME-1761 Item 11)", () => {
  beforeEach(() => {
    toggleSidebar.mockReset();
  });

  it("positions the FAB clear of sticky footers (bottom >= 84px) and keeps Cmd+I working", () => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/evaluations/create"]}>
          <FalconAIFab />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const fab = screen.getByRole("button");
    const styles = window.getComputedStyle(fab);
    expect(parseInt(styles.bottom, 10)).toBeGreaterThanOrEqual(84);
    // The pages that scroll as a whole end above it.
    expect(parseInt(FAB_CLEARANCE_PB.sm, 10)).toBeGreaterThanOrEqual(
      parseInt(styles.bottom, 10) + parseInt(styles.height, 10),
    );

    fireEvent.keyDown(window, { key: "i", metaKey: true });
    expect(toggleSidebar).toHaveBeenCalledTimes(1);
  });
});
