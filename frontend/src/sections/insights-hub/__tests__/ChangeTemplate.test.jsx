import React from "react";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({
    allowed: true,
    reasonCode: null,
    isLoading: false,
    isError: false,
  }),
}));

import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import { setWhyExplainerOverride } from "src/sections/topics/why/whyExplainerFlag";
import ChangeTemplate from "../ChangeTemplate";
import { InsightsHubContext } from "../hubContext";

const theme = createTheme({ palette: palette("light") });
const HUB = { inHub: true, projectId: "p1", hasReports: true };

const renderTemplate = (props = {}, hub = HUB) =>
  render(
    <ThemeProvider theme={theme}>
      <InsightsHubContext.Provider value={hub}>
        <MemoryRouter>
          <ChangeTemplate {...props} />
        </MemoryRouter>
      </InsightsHubContext.Provider>
    </ThemeProvider>,
  );

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("ChangeTemplate", () => {
  it("is a template row that opens What changed, written as the others are", () => {
    renderTemplate();
    const row = screen.getByRole("link", { name: "Why did a number change?" });
    // The explainer list itself, as the design's template opens it.
    expect(row).toHaveAttribute(
      "href",
      paths.dashboard.insightsHub.whyList("p1"),
    );
    // What it opens, in its tooltip, as the design's template row says it.
    expect(row).toHaveAttribute(
      "title",
      "Each number that moved in the last 14 days and what led to it",
    );
    // The template rows' text style, not a size of its own.
    const text = screen.getByText("Why did a number change?");
    expect(text).toHaveClass("MuiTypography-body2");
    expect(screen.queryByRole("heading")).toBeNull();
  });

  it("spans the rail as the other template rows do", () => {
    renderTemplate();
    const row = screen.getByRole("link", { name: "Why did a number change?" });
    // 8px past the left edge and up to the right one, with no width of its
    // own that would stop it 8px short.
    expect(row).toHaveStyle({ marginLeft: "-8px", marginRight: "0px" });
    expect(row).not.toHaveStyle({ width: "100%" });
  });

  it("sits under a heading when it is given one", () => {
    renderTemplate({ heading: "Start from a template" });
    expect(
      screen.getByRole("heading", { name: "Start from a template" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Why did a number change?" }),
    ).toBeInTheDocument();
  });

  it("shows nothing outside the hub or for a project with no Reports", () => {
    const { container, unmount } = renderTemplate({}, { inHub: false });
    expect(container).toBeEmptyDOMElement();
    unmount();
    const none = renderTemplate({}, { ...HUB, hasReports: false });
    expect(none.container).toBeEmptyDOMElement();
  });
});
