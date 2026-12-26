import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { Drawer } from "@mui/material";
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
    isPending: true,
    isError: false,
    data: undefined,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme();
let lastAnchor;

// A viewport of `width` px: every `(max-width: N)` / `(min-width: N)` query
// answers for it.
const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (max ? width <= Number(max[1]) : true) &&
      (min ? width >= Number(min[1]) : true);
    return {
      matches,
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

const open = (onClose = vi.fn(), type = "prompt") => {
  const anchor = document.createElement("button");
  anchor.scrollIntoView = vi.fn();
  document.body.appendChild(anchor);
  lastAnchor = anchor;
  render(
    <ThemeProvider theme={theme}>
      <Drawer open anchor="right">
        <RunTargetPicker
          anchorEl={anchor}
          type={type}
          onPick={vi.fn()}
          onClose={onClose}
          onWrite={vi.fn()}
        />
      </Drawer>
    </ThemeProvider>,
  );
  return screen.getByTestId("run-target-picker");
};

describe("run target picker on a phone", () => {
  const original = window.matchMedia;
  beforeEach(() => {
    document.body.innerHTML = "";
  });
  afterEach(() => {
    window.matchMedia = original;
  });

  it("opens as a full-width bottom sheet at 390 px", () => {
    setViewport(390);
    const paper = open();
    const sheet = paper.closest('[data-testid="run-target-sheet"]');
    expect(sheet).not.toBeNull();
    expect(screen.getByText("Support triage")).toBeInTheDocument();
    expect(screen.getByPlaceholderText("Search prompts")).toBeInTheDocument();
    expect(getComputedStyle(paper).width).toBe("100%");
  });

  it("titles the sheet, offers Close and dims the page behind it", () => {
    setViewport(390);
    const onClose = vi.fn();
    const paper = open(onClose);
    expect(
      within(paper).getByRole("heading", { name: "Choose a prompt" }),
    ).toBeInTheDocument();
    fireEvent.click(within(paper).getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledOnce();
    const backdrop = document.querySelector(".MuiBackdrop-root");
    expect(backdrop).not.toBeNull();
    expect(backdrop.classList.contains("MuiBackdrop-invisible")).toBe(false);
  });

  it("titles the agent sheet for agents", () => {
    setViewport(390);
    const paper = open(vi.fn(), "agent");
    expect(
      within(paper).getByRole("heading", { name: "Choose an agent" }),
    ).toBeInTheDocument();
  });

  it("scrolls the tapped control to the top so it stays visible above the sheet", () => {
    setViewport(390);
    open();
    expect(lastAnchor.scrollIntoView).toHaveBeenCalledWith(
      expect.objectContaining({ block: "start" }),
    );
  });

  it("has no sheet title or Close button on a desktop popover", () => {
    setViewport(1440);
    const paper = open();
    expect(within(paper).queryByRole("heading")).toBeNull();
    expect(within(paper).queryByRole("button", { name: "Close" })).toBeNull();
    expect(lastAnchor.scrollIntoView).not.toHaveBeenCalled();
  });

  it("stays an anchored popover at 1440 px and never wider than the screen", () => {
    setViewport(1440);
    const paper = open();
    expect(paper.closest('[data-testid="run-target-sheet"]')).toBeNull();
    expect(paper.closest(".MuiPopover-root")).not.toBeNull();
    expect(getComputedStyle(paper).maxWidth).toBe("calc(100vw - 16px)");
  });
});
