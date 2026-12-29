// In the New experiment drawer at desktop widths the prompt and agent picker
// is a sheet over the dimmed drawer, not a blank panel that replaces it:
// it has a visible Back, and a click on the dimmed drawer around it closes
// it, as Back and Close do.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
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
  // 1440 px: no phone query matches.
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

const mount = (type = "prompt") => {
  const drawer = document.createElement("div");
  drawer.setAttribute("data-testid", "experiment-drawer");
  const anchor = document.createElement("button");
  anchor.textContent = "Prompt tile";
  drawer.appendChild(anchor);
  document.body.appendChild(drawer);
  const onClose = vi.fn();
  const onPick = vi.fn();
  render(
    <ThemeProvider theme={theme}>
      <RunTargetPicker
        anchorEl={anchor}
        type={type}
        onPick={onPick}
        onClose={onClose}
      />
    </ThemeProvider>,
  );
  const sheet = screen.getByTestId("run-target-picker");
  return {
    drawer,
    sheet,
    root: sheet.closest(".MuiPopover-root"),
    onClose,
    onPick,
  };
};

describe("run picker in the drawer at 1440 px", () => {
  it("has a visible Back next to its title, and Back closes it", () => {
    const { sheet, onClose } = mount();
    const back = within(sheet).getByRole("button", { name: "Back" });
    expect(back).toHaveTextContent("Back");
    expect(
      within(sheet).getByRole("heading", { name: "Choose a prompt" }),
    ).toBeInTheDocument();
    fireEvent.click(back);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("offers Back on the agent picker too", () => {
    const { sheet } = mount("agent");
    expect(
      within(sheet).getByRole("button", { name: "Back" }),
    ).toBeInTheDocument();
    expect(
      within(sheet).getByRole("heading", { name: "Choose an agent" }),
    ).toBeInTheDocument();
  });

  it("closes on a click on the dimmed drawer around it, not on a click inside it", () => {
    const { drawer, sheet, root, onClose, onPick } = mount();
    expect(drawer).toContainElement(root);
    fireEvent.click(within(sheet).getByRole("heading"));
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(root);
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onPick).not.toHaveBeenCalled();
  });

  it("keeps its rows: one click picks a prompt", () => {
    const { sheet, onPick } = mount();
    fireEvent.click(within(sheet).getByText("Support triage"));
    expect(onPick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "p1", name: "Support triage" }),
    );
  });
});
