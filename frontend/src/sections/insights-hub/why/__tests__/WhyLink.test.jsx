import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import { InsightsHubContext } from "../../hubContext";
import { setInsightsHubOverride } from "../../insightsHubFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import WhyLink, { whyLinkTip } from "../WhyLink";

// The inline "Why?" link beside a number that moved, mounted the way a hub
// screen mounts it, with the page it opens reporting what it was given.

const PROJECT = "1b9823aa-866c-400e-b60e-d99ae498d72a";
const FILTERS = [
  { column_id: "attr:language", filter_config: { filter_op: "equals" } },
];

function Opened() {
  const location = useLocation();
  return (
    <div data-testid="opened" data-path={location.pathname}>
      {JSON.stringify(location.state ?? null)}
    </div>
  );
}

function renderLink(props, { inHub = true } = {}) {
  const link = <WhyLink from="topics" {...props} />;
  return render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={["/dashboard/insights/here"]}>
        <Routes>
          <Route
            path="/dashboard/insights/here"
            element={
              inHub ? (
                <InsightsHubContext.Provider
                  value={{ inHub: true, projectId: PROJECT, setProject() {} }}
                >
                  {link}
                </InsightsHubContext.Provider>
              ) : (
                link
              )
            }
          />
          <Route
            path="/dashboard/insights/:id/reports/*"
            element={<Opened />}
          />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const opened = () => {
  const page = screen.getByTestId("opened");
  return {
    path: page.getAttribute("data-path"),
    state: JSON.parse(page.textContent),
  };
};

beforeEach(() => {
  setInsightsHubOverride(true);
  setWhyExplainerOverride(true);
});

afterEach(() => {
  setInsightsHubOverride(null);
  setWhyExplainerOverride(null);
});

describe("WhyLink", () => {
  it("opens a saved explanation, saying where it came from", () => {
    renderLink({ explanationId: "e1", from: "ask" });
    const link = screen.getByRole("link", { name: "Why?" });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/insights/${PROJECT}/reports/why/e1`,
    );
    fireEvent.click(link);
    expect(opened()).toEqual({
      path: `/dashboard/insights/${PROJECT}/reports/why/e1`,
      state: { from: "ask" },
    });
  });

  it("opens the list for a change that fits by timing", () => {
    renderLink({ fit: true });
    const link = screen.getByRole("link", { name: "Why?" });
    expect(link).toHaveAttribute(
      "href",
      `/dashboard/insights/${PROJECT}/reports/why`,
    );
    fireEvent.click(link);
    expect(opened()).toEqual({
      path: `/dashboard/insights/${PROJECT}/reports/why`,
      state: { from: "topics" },
    });
  });

  it("renders nothing without an explanation or a fit", () => {
    renderLink({});
    renderLink({ explanationId: null, fit: false });
    renderLink({ explanationId: "" });
    expect(screen.queryByTestId("why-link")).toBeNull();
  });

  it("carries the filters that were on, and says they are not applied", async () => {
    renderLink({
      explanationId: "e1",
      filters: FILTERS,
      filterText: "Language is Spanish",
    });
    const link = screen.getByRole("link", { name: "Why?" });
    fireEvent.mouseOver(link);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Uses all sessions. Your filter (Language is Spanish) is not applied.",
    );
    fireEvent.click(link);
    expect(opened().state).toEqual({ from: "topics", filters: FILTERS });
  });

  it("carries no filters when none are on", () => {
    renderLink({ explanationId: "e1", filters: [] });
    const link = screen.getByRole("link", { name: "Why?" });
    fireEvent.click(link);
    expect(opened().state).toEqual({ from: "topics" });
  });

  it("keeps the label as the link's name under a tooltip", () => {
    renderLink({ explanationId: "e1", tip: "Prompt v2.4 · Likely" });
    expect(screen.getByRole("link", { name: "Why?" })).toBeInTheDocument();
  });

  it.each([
    ["with the whyExplainer flag off", { flag: false, inHub: true }],
    ["outside the hub", { flag: true, inHub: false }],
  ])("renders nothing %s", (_label, { flag, inHub }) => {
    setWhyExplainerOverride(flag);
    renderLink({ explanationId: "e1" }, { inHub });
    expect(screen.queryByTestId("why-link")).toBeNull();
  });
});

describe("whyLinkTip", () => {
  it("is the caller's own tip without filters", () => {
    expect(whyLinkTip({ tip: "Prompt v2.4 · Likely" })).toBe(
      "Prompt v2.4 · Likely",
    );
    expect(whyLinkTip({})).toBe("");
  });

  it("adds the unfiltered note after the caller's tip", () => {
    expect(
      whyLinkTip({ tip: "See why this changed.", filters: FILTERS }),
    ).toBe(
      "See why this changed. Uses all sessions. Your filter is not applied.",
    );
  });

  it("keeps a tip's own question mark", () => {
    expect(whyLinkTip({ tip: "What changed?", filters: FILTERS })).toBe(
      "What changed? Uses all sessions. Your filter is not applied.",
    );
    expect(whyLinkTip({ tip: "Prompt v2.4", filters: FILTERS })).toBe(
      "Prompt v2.4. Uses all sessions. Your filter is not applied.",
    );
  });
});
