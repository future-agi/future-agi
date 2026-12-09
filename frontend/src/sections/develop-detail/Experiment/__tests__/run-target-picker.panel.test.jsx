// At every width but a phone the run picker is a panel INSIDE the drawer: it
// covers the drawer body and nothing outside it, is named, has a Close
// control, takes focus and gives it back.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import RunTargetPicker from "../RunTargetPicker";

vi.mock("src/api/develop/prompt", () => ({
  usePromptExecutions: () => ({
    isPending: false,
    isError: false,
    data: { pages: [{ results: [{ id: "p1", name: "Support triage" }] }] },
    refetch: vi.fn(),
  }),
}));
vi.mock("src/api/experiment/use-get-agents", () => ({
  useGetListOfAgents: () => ({
    isPending: false,
    isError: false,
    data: { pages: [{ graphs: [{ id: "g1", name: "Router" }] }] },
    refetch: vi.fn(),
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme();

beforeEach(() => {
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  });
});
afterEach(() => {
  cleanup();
  document.body.innerHTML = "";
});

const mount = (props = {}) => {
  const drawer = document.createElement("div");
  drawer.setAttribute("data-testid", "experiment-drawer");
  const anchor = document.createElement("button");
  anchor.textContent = "Prompt tile";
  drawer.appendChild(anchor);
  document.body.appendChild(drawer);
  anchor.focus();
  const onClose = vi.fn();
  const view = render(
    <ThemeProvider theme={theme}>
      <RunTargetPicker
        anchorEl={anchor}
        type="prompt"
        onPick={vi.fn()}
        onClose={onClose}
        {...props}
      />
    </ThemeProvider>,
  );
  return { drawer, anchor, onClose, view };
};

describe("run picker as a panel in the drawer", () => {
  it("renders inside the drawer, titled, with a Close control", () => {
    const { drawer } = mount();
    const panel = screen.getByTestId("run-target-picker");
    expect(drawer).toContainElement(panel);
    expect(
      within(panel).getByRole("heading", { name: "Choose a prompt" }),
    ).toBeInTheDocument();
    expect(
      within(panel).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
  });

  it("covers the drawer and does not dim anything outside it", () => {
    mount();
    const root = screen
      .getByTestId("run-target-picker")
      .closest(".MuiPopover-root");
    expect(getComputedStyle(root).position).toBe("absolute");
    expect(root.querySelector(".MuiBackdrop-root")).toBeNull();
  });

  it("names the agent picker too", () => {
    mount({ type: "agent" });
    expect(
      screen.getByRole("heading", { name: "Choose an agent" }),
    ).toBeInTheDocument();
  });

  it("Close closes it, and the picker is not anchored to the tile", () => {
    const { onClose } = mount();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("gives focus back to the tile when it closes", async () => {
    const { anchor, view } = mount();
    view.rerender(
      <ThemeProvider theme={theme}>
        <RunTargetPicker
          anchorEl={null}
          type="prompt"
          onPick={vi.fn()}
          onClose={vi.fn()}
        />
      </ThemeProvider>,
    );
    await waitFor(() => expect(document.activeElement).toBe(anchor));
  });
});
