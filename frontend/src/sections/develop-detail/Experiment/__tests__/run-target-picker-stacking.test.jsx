import React from "react";
import { render, screen } from "@testing-library/react";
import { Drawer } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import RunTargetPicker from "../RunTargetPicker";

vi.mock("src/api/develop/prompt", () => ({
  usePromptExecutions: () => ({
    isPending: false,
    isError: false,
    data: { pages: [{ results: [] }] },
    refetch: vi.fn(),
  }),
}));
vi.mock("src/api/experiment/use-get-agents", () => ({
  useGetListOfAgents: () => ({
    isPending: true,
    isError: false,
    data: undefined,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme();
const z = (el) => Number(getComputedStyle(el).zIndex);

// The picker is a popover opened from inside the New experiment drawer. A
// popover is its own top-level layer, so it has to sit above the drawer it
// was opened from (and above a drawer hosted at modal level).
const renderInDrawer = (drawerZ) => {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  render(
    <ThemeProvider theme={theme}>
      <Drawer
        open
        anchor="right"
        data-testid="host-drawer"
        sx={{ zIndex: drawerZ }}
      >
        <RunTargetPicker
          anchorEl={anchor}
          type="prompt"
          onPick={vi.fn()}
          onClose={vi.fn()}
        />
      </Drawer>
    </ThemeProvider>,
  );
  const input = screen.getByPlaceholderText("Search prompts");
  return {
    drawer: screen.getByTestId("host-drawer"),
    popover: input.closest(".MuiPopover-root"),
  };
};

describe("run target picker stacking", () => {
  beforeEach(() => {
    document.body.innerHTML = "";
  });

  it("opens above the experiment drawer", () => {
    const { drawer, popover } = renderInDrawer(1099);
    expect(z(popover)).toBeGreaterThan(z(drawer));
  });

  it("opens above a drawer hosted at modal level", () => {
    const { drawer, popover } = renderInDrawer(theme.zIndex.modal);
    expect(z(popover)).toBeGreaterThan(z(drawer));
  });
});
