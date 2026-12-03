import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  details: {},
  projects: { data: [], isLoading: false, isError: false },
  denied: new Set(),
  mounted: [],
  refetch: null,
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: (id) =>
    state.details[id] ?? {
      data: undefined,
      error: null,
      isError: false,
      refetch: state.refetch,
    },
}));
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => state.projects,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: (feature) => state.denied.has(feature),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading</div>,
}));

import { Events, trackEvent } from "src/utils/Mixpanel";
import { CAPABILITY } from "src/hooks/useCapabilities";
import InsightsHubPage from "../InsightsHubPage";
import { useInsightsHub } from "../hubContext";

const theme = createTheme({ palette: palette("light") });
const LAST_PROJECT = "insights-hub-last-project:ws-1";
const PROJECT_GONE = "This project doesn't exist or you don't have access";

// Records each tab page that mounted, so a test can prove one never did.
function Tab({ name }) {
  useEffect(() => {
    state.mounted.push(name);
  }, [name]);
  return <div>{name} page</div>;
}
Tab.propTypes = { name: PropTypes.string.isRequired };

// What a page inside the hub reads about it.
function HubReader() {
  const { inHub, projectId } = useInsightsHub();
  return <div>{`in hub: ${inHub} ${projectId}`}</div>;
}

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

const renderHub = (url) =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route
              path="/dashboard/insights/reports"
              element={<div>pick reports</div>}
            />
            <Route
              path="/dashboard/insights/:observeId"
              element={<InsightsHubPage />}
            >
              <Route
                path="ask"
                element={
                  <>
                    <Tab name="ask" />
                    <HubReader />
                  </>
                }
              />
              <Route path="reports" element={<Tab name="reports" />} />
            </Route>
          </Routes>
          <LocationProbe />
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );

const location = () => screen.getByTestId("location").textContent;
const loaded = (source = "observe") => ({
  data: { id: "p1", name: "Alpha", source },
  error: null,
  isError: false,
  refetch: state.refetch,
});
const tabRow = () => screen.getByRole("navigation", { name: "Insights tabs" });

beforeEach(() => {
  state.details = { p1: loaded(), p2: loaded() };
  state.projects = {
    data: [
      { value: "p1", label: "Alpha" },
      { value: "p2", label: "Beta" },
    ],
    isLoading: false,
    isError: false,
  };
  state.denied = new Set();
  state.mounted = [];
  state.refetch = vi.fn();
  vi.mocked(trackEvent).mockClear();
  window.localStorage.clear();
});

afterEach(() => {
  window.localStorage.clear();
});

describe("InsightsHubPage", () => {
  it("mounts a project's Reports tab inside the hub, with no Observe slots", () => {
    renderHub("/dashboard/insights/p1/reports");
    expect(screen.getByText("reports page")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Insights" })).toBeInTheDocument();
    const tabs = within(tabRow()).getAllByRole("button");
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Ask",
      "Reports",
    ]);
    // Ask and Reports render no toolbar into Observe's portal slots.
    expect(document.getElementById("observe-toolbar-slot")).toBeNull();
    expect(document.getElementById("observe-filter-chips-slot")).toBeNull();
  });

  it("opens Reports for a link that names no tab", () => {
    renderHub("/dashboard/insights/p1");
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(screen.getByText("reports page")).toBeInTheDocument();
  });

  it("never mounts a tab while the project is loading", () => {
    delete state.details.p1;
    renderHub("/dashboard/insights/p1/reports");
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(state.mounted).toEqual([]);
  });

  it.each([
    ["deleted or missing", { statusCode: 404 }],
    ["in another organization", { statusCode: 403 }],
    ["missing (legacy 400)", { statusCode: 400, message: "Project Not Found" }],
  ])(
    "shows the unavailable state for a %s project and never mounts a tab",
    (_label, error) => {
      window.localStorage.setItem(LAST_PROJECT, "p1");
      state.details.p1 = {
        data: undefined,
        error,
        isError: true,
        refetch: state.refetch,
      };
      renderHub("/dashboard/insights/p1/ask");
      expect(screen.getByRole("alert")).toBeInTheDocument();
      expect(state.mounted).toEqual([]);
      // The nav item must not reopen it.
      expect(window.localStorage.getItem(LAST_PROJECT)).toBeNull();
    },
  );

  it("names the project in the not-found state and links back to the hub", () => {
    state.details.p1 = {
      data: undefined,
      error: { statusCode: 404 },
      isError: true,
      refetch: state.refetch,
    };
    renderHub("/dashboard/insights/p1/reports");
    expect(screen.getByText(PROJECT_GONE)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Back to Insights" }),
    ).toHaveAttribute("href", "/dashboard/insights/reports");
  });

  it("offers a retry for a transient failure instead of the tab", () => {
    state.details.p1 = {
      data: undefined,
      error: { statusCode: 500 },
      isError: true,
      refetch: state.refetch,
    };
    renderHub("/dashboard/insights/p1/reports");
    expect(screen.getByText("Could not load this project")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.refetch).toHaveBeenCalledTimes(1);
    expect(state.mounted).toEqual([]);
  });

  it("has no Reports tab for a voice project, and opens Ask for its Reports link", () => {
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1/reports");
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(screen.getByText("ask page")).toBeInTheDocument();
    expect(state.mounted).toEqual(["ask"]);
    expect(
      within(tabRow()).queryByRole("button", { name: /^Reports/ }),
    ).toBeNull();
  });

  it("opens Ask for a voice project's link that names no tab", () => {
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1");
    expect(location()).toBe("/dashboard/insights/p1/ask");
  });

  it.each([
    [
      "observe",
      "/dashboard/insights/p1?report=r1",
      "/dashboard/insights/p1/reports?report=r1",
    ],
    [
      "simulator",
      "/dashboard/insights/p1/reports?report=r1",
      "/dashboard/insights/p1/ask?report=r1",
    ],
  ])(
    "keeps the query string when a %s project's link opens its default tab",
    (source, url, expected) => {
      state.details.p1 = loaded(source);
      renderHub(url);
      expect(location()).toBe(expected);
    },
  );

  it.each([
    ["loading", "loading"],
    ["error", "Could not load this project"],
  ])("previews the %s state with ?state=", (preview, text) => {
    renderHub(`/dashboard/insights/p1/reports?state=${preview}`);
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(state.mounted).toEqual([]);
  });

  it("switches tabs by path and records the change once", () => {
    renderHub("/dashboard/insights/p1/reports?report=r1");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(screen.getByText("ask page")).toBeInTheDocument();
    expect(trackEvent).toHaveBeenCalledWith(Events.insightsHubTabChanged, {
      project_id: "p1",
      from_tab: "reports",
      to_tab: "ask",
    });
    // Clicking the open tab again keeps its URL and sends nothing.
    vi.mocked(trackEvent).mockClear();
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it("records one view per project opened, after the project loads", () => {
    renderHub("/dashboard/insights/p1/reports");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    const views = vi
      .mocked(trackEvent)
      .mock.calls.filter(([name]) => name === Events.insightsHubViewed);
    expect(views).toEqual([
      [Events.insightsHubViewed, { project_id: "p1", tab: "reports" }],
    ]);
  });

  it("opens the same tab for the project chosen in the picker", () => {
    renderHub("/dashboard/insights/p1/ask");
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    fireEvent.click(screen.getByRole("option", { name: "Beta" }));
    expect(location()).toBe("/dashboard/insights/p2/ask");
  });

  it("marks a tab whose feature the organization does not have", () => {
    state.denied = new Set([CAPABILITY.INSIGHTS]);
    renderHub("/dashboard/insights/p1/ask");
    expect(
      within(tabRow()).getByRole("button", {
        name: "Reports, Enterprise feature",
      }),
    ).toBeInTheDocument();
    expect(
      within(tabRow()).getByRole("button", { name: "Ask" }),
    ).toBeInTheDocument();
  });

  it("remembers the project for this workspace", () => {
    renderHub("/dashboard/insights/p2/reports");
    expect(window.localStorage.getItem(LAST_PROJECT)).toBe("p2");
  });
});

describe("useInsightsHub", () => {
  it("tells a page inside the hub which project it shows", () => {
    renderHub("/dashboard/insights/p1/ask");
    expect(screen.getByText("in hub: true p1")).toBeInTheDocument();
  });

  it("tells a page outside the hub that it is not in it", () => {
    render(<HubReader />);
    expect(screen.getByText("in hub: false null")).toBeInTheDocument();
  });
});
