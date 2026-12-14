import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  projects: { data: [], isLoading: false, isError: false },
  workspace: { currentWorkspaceId: "ws-1", isReady: true },
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => state.projects,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => state.workspace,
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading</div>,
}));

import { Events, trackEvent } from "src/utils/Mixpanel";
import PickProject from "../PickProject";
import InsightsHubLanding from "../InsightsHubLanding";

const theme = createTheme({ palette: palette("light") });

function LocationProbe() {
  const { pathname } = useLocation();
  return <output data-testid="location">{pathname}</output>;
}

const hubTree = (url) => (
  <HelmetProvider>
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/dashboard/insights" element={<InsightsHubLanding />} />
          <Route
            path="/dashboard/insights/ask"
            element={<PickProject tab="ask" />}
          />
          <Route
            path="/dashboard/insights/reports"
            element={<PickProject tab="reports" />}
          />
          <Route
            path="/dashboard/insights/:observeId/*"
            element={<div>project hub</div>}
          />
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </ThemeProvider>
  </HelmetProvider>
);
const renderAt = (url) => render(hubTree(url));

const location = () => screen.getByTestId("location").textContent;
const refetch = vi.fn();

beforeEach(() => {
  state.projects = {
    data: [
      { value: "p1", label: "Alpha" },
      { value: "p2", label: "Beta" },
    ],
    isLoading: false,
    isError: false,
    refetch,
  };
  state.workspace = { currentWorkspaceId: "ws-1", isReady: true };
  refetch.mockClear();
  vi.mocked(trackEvent).mockClear();
  window.localStorage.clear();
});

afterEach(() => {
  window.localStorage.clear();
});

describe("PickProject", () => {
  it("asks for a project and opens the tab for the one picked", () => {
    renderAt("/dashboard/insights/ask");
    expect(screen.getByText("Pick a project")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    fireEvent.click(screen.getByRole("option", { name: "Alpha" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
  });

  it("renders the hub and its project menu as blocked boxes for Session Replay", () => {
    renderAt("/dashboard/insights/ask");
    const tabs = screen.getByRole("navigation", { name: "Insights tabs" });
    const root = tabs.closest("[data-sentry-block]");
    expect(root).not.toBeNull();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    // The menu is portalled out of the hub root and blocked on its own.
    const menu = screen
      .getByRole("option", { name: "Alpha" })
      .closest("[data-sentry-block]");
    expect(root.contains(menu)).toBe(false);
    expect(menu.parentElement).toBe(document.body);
  });

  it("switches to the other tab's pick page", () => {
    renderAt("/dashboard/insights/ask");
    const tabs = screen.getByRole("navigation", { name: "Insights tabs" });
    fireEvent.click(within(tabs).getByRole("button", { name: "Reports" }));
    expect(location()).toBe("/dashboard/insights/reports");
  });

  it("records a view with no project", () => {
    renderAt("/dashboard/insights/reports");
    expect(trackEvent).toHaveBeenCalledWith(Events.insightsHubViewed, {
      project_id: null,
      tab: "reports",
    });
  });

  it("points to Observe when the workspace has no projects", () => {
    state.projects = { ...state.projects, data: [] };
    renderAt("/dashboard/insights/reports");
    expect(screen.getByText("No projects yet")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Go to Observe" })).toHaveAttribute(
      "href",
      "/dashboard/observe",
    );
  });

  it("offers a retry when the project list fails", () => {
    state.projects = { ...state.projects, data: undefined, isError: true };
    renderAt("/dashboard/insights/reports");
    expect(screen.getByText("Could not load projects")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["loading", "loading"],
    ["error", "Could not load projects"],
    ["empty", "No projects yet"],
  ])("previews the %s state with ?state=", (preview, text) => {
    render(
      <HelmetProvider>
        <ThemeProvider theme={theme}>
          <MemoryRouter
            initialEntries={[`/dashboard/insights/reports?state=${preview}`]}
          >
            <Routes>
              <Route
                path="/dashboard/insights/reports"
                element={<PickProject tab="reports" />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </HelmetProvider>,
    );
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(screen.queryByText("Pick a project")).toBeNull();
  });
});

describe("InsightsHubLanding", () => {
  it("opens the Reports pick page when no project is remembered", () => {
    renderAt("/dashboard/insights");
    expect(location()).toBe("/dashboard/insights/reports");
  });

  it("reopens the project last used in this workspace", () => {
    window.localStorage.setItem("insights-hub-last-project:ws-1", "p2");
    renderAt("/dashboard/insights");
    expect(location()).toBe("/dashboard/insights/p2");
    expect(screen.getByText("project hub")).toBeInTheDocument();
  });

  it("ignores a project remembered in another workspace", () => {
    window.localStorage.setItem("insights-hub-last-project:ws-2", "p2");
    renderAt("/dashboard/insights");
    expect(location()).toBe("/dashboard/insights/reports");
  });
});

describe("InsightsHubLanding before the workspace is known", () => {
  it("waits for the workspace, then reopens its last project", () => {
    window.localStorage.setItem("insights-hub-last-project:ws-1", "p2");
    state.workspace = { currentWorkspaceId: null, isReady: false };
    const { rerender } = renderAt("/dashboard/insights");
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(location()).toBe("/dashboard/insights");

    state.workspace = { currentWorkspaceId: "ws-1", isReady: true };
    rerender(hubTree("/dashboard/insights"));
    expect(location()).toBe("/dashboard/insights/p2");
  });
});
