// The projects list pages render at stock density (8px spacing step) inside an
// app that uses the compact density everywhere else.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { cleanup, render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { spacing as compactSpacing } from "src/theme/spacing";
import { typography as compactTypography } from "src/theme/typography";

vi.mock("src/sections/project/ObserveListView", async () => {
  const { useTheme } = await import("@mui/material/styles");
  function ObserveListViewProbe() {
    const theme = useTheme();
    return <span data-testid="observe-list" data-spacing={theme.spacing(1)} />;
  }
  return { default: ObserveListViewProbe };
});

vi.mock("src/sections/project/ExperimentListView", async () => {
  const { useTheme } = await import("@mui/material/styles");
  function ExperimentListViewProbe() {
    const theme = useTheme();
    return (
      <span data-testid="experiment-list" data-spacing={theme.spacing(1)} />
    );
  }
  return { default: ExperimentListViewProbe };
});

vi.mock("src/sections/project/ProjectWrapperView", async () => {
  const { useTheme } = await import("@mui/material/styles");
  function ProjectWrapperViewProbe() {
    const theme = useTheme();
    return (
      <span data-testid="project-wrapper" data-spacing={theme.spacing(1)} />
    );
  }
  return { default: ProjectWrapperViewProbe };
});

import ObserveList from "../ObserveList";
import ProjectWrapper from "../ProjectWrapper";
import ProjectList from "../ProjectList";

const appTheme = createTheme({
  palette: palette("light"),
  spacing: compactSpacing,
  typography: compactTypography,
});

afterEach(cleanup);

describe("projects list density", () => {
  it("renders the Observe projects list at the 8px spacing step", () => {
    render(<ObserveList />, { theme: appTheme });
    expect(screen.getByTestId("observe-list").dataset.spacing).toBe("8px");
  });

  it("renders the Experiment projects list at the 8px spacing step", () => {
    render(<ProjectList />, { theme: appTheme });
    expect(screen.getByTestId("experiment-list").dataset.spacing).toBe("8px");
  });

  it("renders the projects page wrapper at the 8px spacing step", () => {
    render(<ProjectWrapper />, { theme: appTheme });
    expect(screen.getByTestId("project-wrapper").dataset.spacing).toBe("8px");
  });
});
