import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import RunTargetPicker from "../RunTargetPicker";

vi.mock("src/api/develop/prompt", () => ({
  usePromptExecutions: () => ({
    isPending: true,
    isError: false,
    data: undefined,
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

afterEach(cleanup);

const mount = (mode) => {
  window.matchMedia = (query) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  });
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  return render(
    <ThemeProvider theme={createTheme({ palette: palette(mode) })}>
      <RunTargetPicker
        anchorEl={anchor}
        type="prompt"
        onPick={vi.fn()}
        onClose={vi.fn()}
      />
    </ThemeProvider>,
  );
};

describe("run picker loading rows", () => {
  it("draws each loading bar across the full row width", () => {
    mount("light");
    const panel = screen.getByTestId("run-target-picker");
    const bars = panel.querySelectorAll(".MuiSkeleton-root");
    expect(bars.length).toBeGreaterThanOrEqual(3);
    bars.forEach((bar) => expect(bar.style.width).toBe("100%"));
    expect(within(panel).queryByText("No saved prompts")).toBeNull();
  });

  it("uses a visible step from the dark surface for the bars", () => {
    mount("dark");
    const bar = screen
      .getByTestId("run-target-picker")
      .querySelector(".MuiSkeleton-root");
    expect(getComputedStyle(bar).backgroundColor).toBe("rgb(63, 63, 70)");
  });

  it("uses the light step in light mode", () => {
    mount("light");
    const bar = screen
      .getByTestId("run-target-picker")
      .querySelector(".MuiSkeleton-root");
    expect(getComputedStyle(bar).backgroundColor).toBe("rgb(228, 228, 231)");
  });
});
