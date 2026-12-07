import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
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
import { setTopicsTabOverride } from "../topicsTabFlag";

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
            path="/dashboard/insights/topics"
            element={<PickProject tab="topics" />}
          />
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

describe("the Topics pick page and landing, by the topicsTab flag", () => {
  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setTopicsTabOverride(null);
  });

  it("sends the Topics pick page to the Reports one while the flag is off", () => {
    renderAt("/dashboard/insights/topics");
    expect(location()).toBe("/dashboard/insights/reports");
    expect(screen.getByText("Pick a project")).toBeInTheDocument();
    const tabs = screen.getByRole("navigation", { name: "Insights tabs" });
    expect(within(tabs).queryByRole("button", { name: "Topics" })).toBeNull();
  });

  it("shows the Topics pick page, Topics first, with the flag on", () => {
    setTopicsTabOverride(true);
    renderAt("/dashboard/insights/topics");
    expect(location()).toBe("/dashboard/insights/topics");
    const tabs = screen.getByRole("navigation", { name: "Insights tabs" });
    expect(
      within(tabs)
        .getAllByRole("button")
        .map((tab) => tab.getAttribute("aria-label")),
    ).toEqual(["Topics", "Ask", "Reports"]);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    fireEvent.click(screen.getByRole("option", { name: "Alpha" }));
    expect(location()).toBe("/dashboard/insights/p1/topics");
  });

  it("lands on the Topics pick page with the flag on and no remembered project", () => {
    setTopicsTabOverride(true);
    renderAt("/dashboard/insights");
    expect(location()).toBe("/dashboard/insights/topics");
  });

  it("disables the How they fit together links until a project is picked", async () => {
    setTopicsTabOverride(true);
    renderAt("/dashboard/insights/topics");
    fireEvent.click(
      screen.getByRole("button", { name: "How they fit together" }),
    );
    const dialog = screen.getByRole("dialog", {
      name: "How they fit together",
    });
    const links = within(dialog).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("aria-label"))).toEqual([
      "Topics, What's happening?",
      "Ask, Is this happening?",
      "Reports, Why is it happening?",
    ]);
    links.forEach((link) => {
      expect(link).toHaveAttribute("aria-disabled", "true");
      expect(link).not.toHaveAttribute("href");
    });
    fireEvent.click(links[2]);
    expect(location()).toBe("/dashboard/insights/topics");
    fireEvent.mouseOver(links[2]);
    expect(await screen.findByText("Pick a project first")).toBeInTheDocument();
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
