import React, { useEffect } from "react";
import PropTypes from "prop-types";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useOutletContext,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  details: {},
  projects: { data: [], isLoading: false, isError: false },
  denied: new Set(),
  mounted: [],
  broken: new Set(),
  refetch: null,
  // Each project's Topics report, by project id, where a test gives one.
  topics: {},
  // The project's Topics settings read (E01), for "How Topics counts".
  topicsConfig: { data: undefined, isLoading: true, isError: false },
  // Whether the organization has Insights (useFeatureAllowed).
  insightsAllowed: true,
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
// One fixture of catalog rows for both hooks, as they share one query.
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectCatalog: () => state.projects,
  useObserveProjectList: () => ({
    ...state.projects,
    data: state.projects.data?.map((p) => ({ value: p.id, label: p.name })),
  }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: state.insightsAllowed }),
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
// The Topics tab's reads, already answered: each project's report is at
// hand, as it is once read.
vi.mock("src/sections/topics/explore/topicsApi", () => ({
  useTopicSources: () => ({ sources: {} }),
  useTopicsOverview: (projectId) =>
    state.topics[projectId] ?? {
      source: null,
      run: null,
      overview: null,
      isLoading: false,
      isError: false,
      refetch: () => {},
    },
}));
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: () => state.topicsConfig,
  }),
);
// The project's prices (E38), unread: the popover's cost line waits for
// them (HubFrame.test covers the line itself).
vi.mock("src/sections/topics/explore/live/liveApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useLiveRead: () => ({ data: undefined, isLoading: true, isError: false }),
}));
// The header's change badge read (WhyEntry tests cover it).
vi.mock("src/sections/topics/why/whyEntry", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangesSummary: () => ({ data: undefined }),
}));
// A link to one explanation starts its read early (whyPrefetch.test covers
// what it starts).
const prefetch = vi.hoisted(() => ({ link: vi.fn() }));
vi.mock("src/sections/topics/why/whyPrefetch", () => ({
  prefetchWhyLink: prefetch.link,
}));
// The Reports tab starts its reads early too (insightsPrefetch.test covers
// what it starts).
const reportsRead = vi.hoisted(() => vi.fn());
vi.mock("src/sections/projects/Insights/insightsPrefetch", () => ({
  useEarlyReportsRead: (...args) => reportsRead(...args),
}));
// And the Topics landing (earlyOverviewRead.test covers what it starts).
const overviewRead = vi.hoisted(() => vi.fn());
vi.mock("src/sections/topics/explore/live/earlyOverviewRead", () => ({
  useEarlyOverviewRead: (...args) => overviewRead(...args),
}));
// Records each tooltip's title, then renders the real tooltip: the header's
// ⓘ is an icon jsdom does not draw, so hovering it is not a reliable check.
const tooltipSpy = vi.hoisted(() => vi.fn());
vi.mock("@mui/material", async (importOriginal) => {
  const actual = await importOriginal();
  const { createElement, forwardRef } = await import("react");
  return {
    ...actual,
    Tooltip: forwardRef(function Tooltip(props, ref) {
      tooltipSpy(props.title);
      return createElement(actual.Tooltip, { ...props, ref });
    }),
  };
});

import { enqueueSnackbar } from "notistack";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { CAPABILITY } from "src/hooks/useCapabilities";
import configsFixture from "src/sections/projects/Insights/__tests__/fixtures/configs.json";
import runFixture from "src/sections/projects/Insights/__tests__/fixtures/run_sessions_failures_v2.json";
import InsightsHubPage from "../InsightsHubPage";
import TopicsOverview from "src/sections/topics/explore/TopicsOverview";
import { topicsOverview } from "src/sections/topics/explore/topicsFromInsights";
import { useInsightsHub } from "../hubContext";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import { setTopicsExploreOverride } from "src/sections/topics/topicsExploreFlag";
import { setTopicsLiveOverride } from "src/sections/topics/topicsLiveFlag";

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

// The Reports tab, which throws while it renders for a project in state.broken.
function ReportsTab() {
  const { observeId } = useParams();
  if (state.broken.has(observeId)) throw new Error("Reports tab broke");
  return <Tab name="reports" />;
}

// What a page inside the hub reads about it.
function HubReader() {
  const { inHub, projectId } = useInsightsHub();
  return <div>{`in hub: ${inHub} ${projectId}`}</div>;
}

// What a page below a tab reads from the hub's outlet.
function OutletReader() {
  const hub = useOutletContext();
  return <div>{`outlet project: ${hub?.project?.name}`}</div>;
}

// A stand-in Topics page: applies one filter as the page does, and shows
// what a switch from another project carried here.
const PROBE_ROW = {
  field: "model",
  fieldType: "string",
  operator: "in",
  value: ["x"],
};
function CohortProbe() {
  const { liveCohorts } = useOutletContext();
  const [, setParams] = useSearchParams();
  const carried = liveCohorts.peekCarried();
  const apply = () => setParams({ cohort: liveCohorts.save([PROBE_ROW]) });
  return (
    <>
      <output data-testid="carried">
        {carried
          ? `${carried.rows.map((row) => row.field)} from ${carried.from}`
          : "none"}
      </output>
      <button type="button" onClick={apply}>
        Apply the probe filter
      </button>
    </>
  );
}

function ReportsReader() {
  const { hasReports } = useInsightsHub();
  return <div>{`has reports: ${hasReports}`}</div>;
}

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

// `topics`: the Topics tab's page, a stand-in unless a test mounts the real one.
const hubTree = (url, topics = <Tab name="topics" />) => (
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
                  <ReportsReader />
                </>
              }
            />
            <Route path="reports" element={<ReportsTab />} />
            {/* As routes/sections/dashboard.jsx registers them. */}
            <Route path="topics" element={topics} />
            <Route
              path="topics/:lens/:topicId"
              element={<Tab name="topic" />}
            />
            <Route
              path="reports/why/:explanationId"
              element={
                <>
                  <Tab name="why" />
                  <OutletReader />
                </>
              }
            />
          </Route>
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </ThemeProvider>
  </HelmetProvider>
);
const renderHub = (url) => render(hubTree(url));

const location = () => screen.getByTestId("location").textContent;
const loaded = (source = "observe") => ({
  data: { id: "p1", name: "Alpha", source },
  error: null,
  isError: false,
  refetch: state.refetch,
});
const tabRow = () => screen.getByRole("navigation", { name: "Insights tabs" });
const eventCalls = (event) =>
  vi.mocked(trackEvent).mock.calls.filter(([name]) => name === event);
const pickProject = (label) => {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
  fireEvent.click(screen.getByRole("option", { name: label }));
};

beforeEach(() => {
  state.details = { p1: loaded(), p2: loaded() };
  state.projects = {
    data: [
      { id: "p1", name: "Alpha", last_30_days_vol: 10 },
      { id: "p2", name: "Beta", last_30_days_vol: 20 },
      { id: "p3", name: "Alpine", last_30_days_vol: null },
    ],
    isLoading: false,
    isError: false,
  };
  state.denied = new Set();
  state.mounted = [];
  state.broken = new Set();
  state.refetch = vi.fn();
  state.topics = {};
  state.topicsConfig = { data: undefined, isLoading: true, isError: false };
  vi.mocked(trackEvent).mockClear();
  vi.mocked(enqueueSnackbar).mockClear();
  window.localStorage.clear();
});

afterEach(() => {
  window.localStorage.clear();
});

describe("InsightsHubPage", () => {
  beforeEach(() => {
    setTopicsTabOverride(false);
  });

  afterEach(() => {
    cleanup();
    setTopicsTabOverride(null);
  });

  it("mounts a project's Reports tab inside the hub, with no Observe slots", () => {
    renderHub("/dashboard/insights/p1/reports");
    expect(screen.getByText("reports page")).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Insights" }),
    ).toBeInTheDocument();
    // The tab row's own assistant button is for phones only (the floating
    // button stands in from sm up), so it sits in its xs-only wrapper. jsdom
    // applies no media query, so the wrapper is what shows it.
    const assistant = screen.getByRole("button", { name: "Ask Falcon AI" });
    expect(screen.getByTestId("hub-assistant-xs")).toContainElement(assistant);
    const tabs = within(tabRow()).getAllByRole("button");
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Ask",
      "Insights",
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
    expect(trackEvent).not.toHaveBeenCalled();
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
      // No view event carries the unverified id from the URL.
      expect(trackEvent).not.toHaveBeenCalled();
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
      screen.getByRole("link", { name: "Back to the Insights hub" }),
    ).toHaveAttribute("href", "/dashboard/insights/reports");
  });

  // A mistyped link: no retry can find it, so it is the unavailable page
  // with its way back, and no Auto refresh for a project that isn't there.
  it("shows a link whose id is no project id as unavailable, with no Auto refresh", () => {
    setTopicsTabOverride(true);
    try {
      state.details["not-a-project"] = {
        data: undefined,
        error: { statusCode: 400, message: "Invalid project id" },
        isError: true,
        refetch: state.refetch,
      };
      renderHub("/dashboard/insights/not-a-project/ask");
      expect(screen.getByText(PROJECT_GONE)).toBeInTheDocument();
      expect(
        screen.getByRole("link", { name: "Back to the Insights hub" }),
      ).toHaveAttribute("href", "/dashboard/insights/ask");
      expect(screen.queryByText("Could not load this project")).toBeNull();
      expect(
        screen.queryByRole("switch", { name: "Auto refresh (10s)" }),
      ).toBeNull();
      expect(state.mounted).toEqual([]);
    } finally {
      setTopicsTabOverride(null);
    }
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

  it("gives a voice project its Reports tab, and keeps its Reports link there", () => {
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1/reports");
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(screen.getByText("reports page")).toBeInTheDocument();
    expect(state.mounted).toEqual(["reports"]);
    const tabs = within(tabRow()).getAllByRole("button");
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Ask",
      "Insights",
    ]);
  });

  it("opens Reports for a voice project's link that names no tab", () => {
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1");
    expect(location()).toBe("/dashboard/insights/p1/reports");
  });

  it.each([
    [
      "observe",
      "/dashboard/insights/p1?report=r1",
      "/dashboard/insights/p1/reports?report=r1",
    ],
    [
      "simulator",
      "/dashboard/insights/p1?report=r1",
      "/dashboard/insights/p1/reports?report=r1",
    ],
  ])(
    "keeps the query string when a %s project's link opens its default tab",
    (source, url, expected) => {
      state.details.p1 = loaded(source);
      renderHub(url);
      expect(location()).toBe(expected);
    },
  );

  // Ask and Reports preview their own loading and error states (their
  // rail's skeleton, their error panel), not the hub's.
  it.each([
    ["reports", "loading"],
    ["reports", "error"],
    ["ask", "loading"],
    ["ask", "error"],
  ])("leaves the %s tab's ?state=%s to the tab", (tab, preview) => {
    renderHub(`/dashboard/insights/p1/${tab}?state=${preview}`);
    expect(location()).toBe(`/dashboard/insights/p1/${tab}?state=${preview}`);
    expect(state.mounted).toEqual([tab]);
    expect(screen.queryByText("Could not load this project")).toBeNull();
  });

  // Reports' list, open report and run start beside the project check;
  // a preview of the tab's states and other tabs read nothing.
  it("starts the Reports tab's reads with the hub", () => {
    reportsRead.mockClear();
    renderHub("/dashboard/insights/p1/reports?report=r1");
    expect(reportsRead).toHaveBeenCalledWith("p1", true, expect.anything());
    expect(reportsRead.mock.calls.at(-1)[2].get("report")).toBe("r1");
    // The Topics landing's reads start only on the Topics tab.
    expect(overviewRead.mock.calls.every(([, open]) => !open)).toBe(true);
  });

  // The early reads are Insights data: an organization without Insights
  // reads none of them, as the tabs' own gates read nothing.
  it("starts no early Insights read for an organization without Insights", () => {
    state.insightsAllowed = false;
    try {
      reportsRead.mockClear();
      prefetch.link.mockClear();
      renderHub("/dashboard/insights/p1/reports?report=r1");
      expect(reportsRead).toHaveBeenCalled();
      expect(reportsRead.mock.calls.every(([, open]) => !open)).toBe(true);
      expect(prefetch.link).not.toHaveBeenCalled();
    } finally {
      state.insightsAllowed = true;
    }
  });

  // A link to a deleted, mistyped or someone else's project shows the
  // unavailable page and reads nothing of Reports: not while its check
  // runs (the id is not one this browser opened), nor once it fails.
  it("starts no early read for a project link it cannot show", () => {
    reportsRead.mockClear();
    prefetch.link.mockClear();
    state.details.gone = {
      data: undefined,
      error: null,
      isError: false,
      refetch: state.refetch,
    };
    const { unmount } = renderHub("/dashboard/insights/gone/reports?report=r1");
    expect(reportsRead.mock.calls.every(([, open]) => !open)).toBe(true);
    unmount();
    state.details.gone = {
      data: undefined,
      error: { statusCode: 404 },
      isError: true,
      refetch: state.refetch,
    };
    renderHub("/dashboard/insights/gone/reports?report=r1");
    expect(screen.getByText(PROJECT_GONE)).toBeInTheDocument();
    expect(reportsRead).toHaveBeenCalled();
    expect(reportsRead.mock.calls.every(([, open]) => !open)).toBe(true);
    cleanup();
    renderHub("/dashboard/insights/gone/reports/why/e1");
    expect(prefetch.link).not.toHaveBeenCalled();
  });

  it.each([
    "/dashboard/insights/p1/reports?state=loading",
    "/dashboard/insights/p1/ask",
  ])("starts no Reports read for %s", (url) => {
    reportsRead.mockClear();
    renderHub(url);
    expect(reportsRead).toHaveBeenCalled();
    expect(reportsRead.mock.calls.every(([, open]) => !open)).toBe(true);
  });

  it.each([
    ["loading", "loading"],
    ["error", "Could not load this project"],
  ])("previews the hub's %s state while the project loads", (preview, text) => {
    state.details.p1 = { data: undefined, isLoading: true, isError: false };
    renderHub(`/dashboard/insights/p1/reports?state=${preview}`);
    expect(screen.getByText(text)).toBeInTheDocument();
    expect(state.mounted).toEqual([]);
  });

  it.each(["reports", "ask"])(
    "leaves ?state=empty to the %s tab, which previews its own",
    (tab) => {
      renderHub(`/dashboard/insights/p1/${tab}?state=empty`);
      expect(location()).toBe(`/dashboard/insights/p1/${tab}?state=empty`);
      expect(state.mounted).toEqual([tab]);
    },
  );

  it("keeps Reports open for a page below it, which previews its own states", () => {
    renderHub("/dashboard/insights/p1/reports/why/e1?state=error");
    expect(location()).toBe(
      "/dashboard/insights/p1/reports/why/e1?state=error",
    );
    expect(screen.getByText("why page")).toBeInTheDocument();
    expect(screen.queryByText("Could not load this project")).toBeNull();
    expect(eventCalls(Events.insightsHubViewed)).toEqual([
      [Events.insightsHubViewed, { project_id: "p1", tab: "reports" }],
    ]);
  });

  it("hands a page below a tab the project it checked", () => {
    renderHub("/dashboard/insights/p1/reports/why/e1");
    expect(screen.getByText("outlet project: Alpha")).toBeInTheDocument();
  });

  it("starts an explanation's read while it checks the project", () => {
    prefetch.link.mockClear();
    // The project this browser last opened is still being read: the
    // explanation's read starts anyway.
    window.localStorage.setItem(LAST_PROJECT, "p1");
    state.details.p1 = {
      data: undefined,
      error: null,
      isError: false,
      refetch: state.refetch,
    };
    renderHub("/dashboard/insights/p1/reports/why/e1");
    expect(screen.queryByText("why page")).toBeNull();
    expect(prefetch.link).toHaveBeenCalledWith(
      undefined,
      "/dashboard/insights/p1/reports/why/e1",
    );
    // A preview of the page's own states reads nothing.
    cleanup();
    prefetch.link.mockClear();
    renderHub("/dashboard/insights/p1/reports/why/e1?state=error");
    expect(prefetch.link).not.toHaveBeenCalled();
  });

  it("underlines Reports on an explanation opened from another tab", () => {
    // The design: the explainer is a Reports page, "the tab underline is on
    // Insights", whatever tab it was opened from (Ask here).
    renderHub({
      pathname: "/dashboard/insights/p1/reports/why/e1",
      state: { from: "ask" },
    });
    const row = within(tabRow());
    expect(row.getByRole("button", { name: "Insights" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(row.getByRole("button", { name: "Ask" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("goes back to Reports when its tab is clicked on a page below it", () => {
    renderHub("/dashboard/insights/p1/reports/why/e1");
    expect(screen.getByText("why page")).toBeInTheDocument();
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Insights" }));
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(screen.getByText("reports page")).toBeInTheDocument();
    // Still the same tab: no tab change is recorded.
    expect(eventCalls(Events.insightsHubTabChanged)).toEqual([]);
  });

  it("keeps a voice project's link to a page below Reports", () => {
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1/reports/why/e1");
    expect(location()).toBe("/dashboard/insights/p1/reports/why/e1");
    expect(state.mounted).toEqual(["why"]);
  });

  it("switches tabs by path and records the change once", () => {
    renderHub("/dashboard/insights/p1/reports?report=r1");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(screen.getByText("ask page")).toBeInTheDocument();
    expect(eventCalls(Events.insightsHubTabChanged)).toEqual([
      [
        Events.insightsHubTabChanged,
        { project_id: "p1", from_tab: "reports", to_tab: "ask" },
      ],
    ]);
    // Clicking the open tab again keeps its URL and sends nothing.
    vi.mocked(trackEvent).mockClear();
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it("records one view for a project, not another on a tab change", () => {
    renderHub("/dashboard/insights/p1/reports");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(eventCalls(Events.insightsHubViewed)).toEqual([
      [Events.insightsHubViewed, { project_id: "p1", tab: "reports" }],
    ]);
  });

  it("records the view only once the project loads", () => {
    delete state.details.p1;
    const url = "/dashboard/insights/p1/reports";
    const { rerender } = renderHub(url);
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(trackEvent).not.toHaveBeenCalled();

    state.details.p1 = loaded();
    rerender(hubTree(url));
    expect(screen.getByText("reports page")).toBeInTheDocument();
    expect(eventCalls(Events.insightsHubViewed)).toEqual([
      [Events.insightsHubViewed, { project_id: "p1", tab: "reports" }],
    ]);
  });

  it("records a view for each project opened from the picker", () => {
    renderHub("/dashboard/insights/p1/reports");
    pickProject("Beta");
    expect(location()).toBe("/dashboard/insights/p2/reports");
    expect(eventCalls(Events.insightsHubViewed)).toEqual([
      [Events.insightsHubViewed, { project_id: "p1", tab: "reports" }],
      [Events.insightsHubViewed, { project_id: "p2", tab: "reports" }],
    ]);
  });

  it("opens the same tab for the project chosen in the picker", () => {
    renderHub("/dashboard/insights/p1/ask");
    pickProject("Beta");
    expect(location()).toBe("/dashboard/insights/p2/ask");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Switched to Beta. Everything on this page now uses its data.",
      { variant: "info" },
    );
  });

  it("shows the open project in the picker and does nothing when it is picked again", () => {
    renderHub("/dashboard/insights/p1/ask?run=r1");
    expect(screen.getByRole("combobox", { name: "Project" })).toHaveValue(
      "Alpha",
    );
    pickProject("Alpha");
    expect(location()).toBe("/dashboard/insights/p1/ask?run=r1");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("filters the picker by name as you type", async () => {
    const user = userEvent.setup();
    renderHub("/dashboard/insights/p1/reports");
    const input = screen.getByRole("combobox", { name: "Project" });
    await user.clear(input);
    await user.type(input, "alp");
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Alpha", "Alpine"]);
    await user.clear(input);
    await user.type(input, "zz");
    expect(screen.queryAllByRole("option")).toEqual([]);
    expect(screen.getByText("No matching project")).toBeInTheDocument();
  });

  it("switches project from the keyboard", async () => {
    const user = userEvent.setup();
    renderHub("/dashboard/insights/p1/reports");
    const input = screen.getByRole("combobox", { name: "Project" });
    input.focus();
    await user.clear(input);
    await user.keyboard("bet");
    // The first match is highlighted, so Enter picks it.
    await user.keyboard("{Enter}");
    expect(location()).toBe("/dashboard/insights/p2/reports");
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Switched to Beta. Everything on this page now uses its data.",
      { variant: "info" },
    );
  });

  describe("a tab that fails to render", () => {
    let consoleError;

    beforeEach(() => {
      // React reports the caught render error on the console.
      consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
    });

    afterEach(() => {
      consoleError.mockRestore();
    });

    it("renders again when the picker returns to a project that worked", () => {
      state.broken = new Set(["p2"]);
      renderHub("/dashboard/insights/p1/reports");
      expect(screen.getByText("reports page")).toBeInTheDocument();

      pickProject("Beta");
      expect(screen.getByText("Could not load this tab")).toBeInTheDocument();

      // p1's details are cached, so the page does not pass through its loader.
      pickProject("Alpha");
      expect(location()).toBe("/dashboard/insights/p1/reports");
      expect(screen.getByText("reports page")).toBeInTheDocument();
      expect(screen.queryByText("Could not load this tab")).toBeNull();
    });

    it("renders the next tab chosen on the same project", () => {
      state.broken = new Set(["p1"]);
      renderHub("/dashboard/insights/p1/reports");
      expect(screen.getByText("Could not load this tab")).toBeInTheDocument();

      fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
      expect(location()).toBe("/dashboard/insights/p1/ask");
      expect(screen.getByText("ask page")).toBeInTheDocument();
      expect(screen.queryByText("Could not load this tab")).toBeNull();
    });
  });

  it("marks a tab whose feature the organization does not have", () => {
    state.denied = new Set([CAPABILITY.INSIGHTS]);
    renderHub("/dashboard/insights/p1/ask");
    expect(
      within(tabRow()).getByRole("button", {
        name: "Insights, Enterprise feature",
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

  it.each([
    ["observe", "true"],
    ["simulator", "true"],
  ])("tells a page whether a %s project has a Reports tab", (source, has) => {
    state.details.p1 = loaded(source);
    renderHub("/dashboard/insights/p1/ask");
    expect(screen.getByText(`has reports: ${has}`)).toBeInTheDocument();
  });

  it("tells a page outside the hub there is no Reports tab", () => {
    render(<ReportsReader />);
    expect(screen.getByText("has reports: false")).toBeInTheDocument();
  });
});

describe("InsightsHubPage with the topicsTab flag", () => {
  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setTopicsTabOverride(null);
    setTopicsExploreOverride(null);
    setTopicsLiveOverride(null);
  });

  it("carries the Topics filters to the project picked next, in memory", () => {
    setTopicsTabOverride(true);
    render(hubTree("/dashboard/insights/p1/topics", <CohortProbe />));
    expect(screen.getByTestId("carried")).toHaveTextContent("none");
    fireEvent.click(
      screen.getByRole("button", { name: "Apply the probe filter" }),
    );
    expect(location()).toMatch(/cohort=/);
    pickProject("Beta");
    expect(location()).toBe("/dashboard/insights/p2/topics");
    expect(screen.getByTestId("carried")).toHaveTextContent("model from p1");
  });

  it("adds Topics first and opens it for a link that names no tab", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1");
    expect(location()).toBe("/dashboard/insights/p1/topics");
    const tabs = within(tabRow()).getAllByRole("button");
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Topics",
      "Ask",
      "Insights",
    ]);
  });

  it("mounts the Topics tab for its link", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics?lens=short");
    expect(location()).toBe("/dashboard/insights/p1/topics?lens=short");
    expect(state.mounted).toEqual(["topics"]);
  });

  it("opens the picked project's Topics unfiltered by the last project's Find", () => {
    setTopicsTabOverride(true);
    setTopicsExploreOverride(false);
    setTopicsLiveOverride(false);
    const run = runFixture.result;
    const config = configsFixture.result.configs.find(
      (c) => c.id === run.config_id,
    );
    // A project's report of these topics ([id, name, sessions]), read.
    const report = (topics) => {
      const overview = topicsOverview("want", config, {
        ...run,
        result: {
          totals: { count: topics.reduce((sum, [, , n]) => sum + n, 0) },
          categories: topics.map(([id, name, count]) => ({
            id,
            name,
            level: 1,
            stats: { count },
          })),
        },
      });
      return {
        source: { config, run },
        run,
        overview,
        isLoading: false,
        isError: false,
        refetch: () => {},
      };
    };
    // Both projects' details and reports are at hand, so the picker opens
    // the second in place, the Topics tab still mounted.
    state.topics = {
      p1: report([
        ["bill", "Billing", 3],
        ["refund", "Refunds", 1],
      ]),
      p2: report([
        ["ship", "Shipping", 3],
        ["order", "Orders", 1],
      ]),
    };
    const FIND = "Find a topic by name";
    // The topic ids of a project's rows, top to bottom.
    const rows = (projectId) =>
      screen
        .getAllByRole("link")
        .map((link) => link.getAttribute("href"))
        .filter((href) =>
          href?.startsWith(`/dashboard/insights/${projectId}/topics/want/`),
        )
        .map((href) => href.split("/").pop());
    render(hubTree("/dashboard/insights/p1/topics", <TopicsOverview />));
    expect(rows("p1")).toEqual(["bill", "refund"]);
    fireEvent.click(screen.getByRole("button", { name: FIND }));
    fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
      target: { value: "Bill" },
    });
    expect(rows("p1")).toEqual(["bill"]);

    pickProject("Beta");
    expect(location()).toBe("/dashboard/insights/p2/topics");
    // Every one of its topics, Find closed, and empty when opened.
    expect(rows("p2")).toEqual(["ship", "order"]);
    expect(screen.queryByText(/No topic name contains/)).toBeNull();
    expect(screen.queryByRole("textbox", { name: FIND })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: FIND }));
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("");

    // Within a project, a lens switch keeps the search.
    fireEvent.change(screen.getByRole("textbox", { name: FIND }), {
      target: { value: "Ship" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^How users feel/ }));
    expect(location()).toBe("/dashboard/insights/p2/topics?lens=feel");
    expect(screen.getByRole("textbox", { name: FIND })).toHaveValue("Ship");
  });

  it("mounts a topic page under the Topics tab", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics/short/t1?example=u1");
    expect(location()).toBe(
      "/dashboard/insights/p1/topics/short/t1?example=u1",
    );
    expect(state.mounted).toEqual(["topic"]);
  });

  it.each(["loading", "error"])(
    "leaves a topic page's %s preview to the topic page",
    (preview) => {
      setTopicsTabOverride(true);
      renderHub(`/dashboard/insights/p1/topics/short/t1?state=${preview}`);
      expect(state.mounted).toEqual(["topic"]);
      expect(screen.queryByText("Could not load this project")).toBeNull();
    },
  );

  it("still previews its own states on the Topics tab", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics?state=error");
    expect(screen.getByText("Could not load this project")).toBeInTheDocument();
    expect(state.mounted).toEqual([]);
  });

  it("goes back to the topic's lens from a topic page through the Topics tab", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics/short/t1");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Topics" }));
    expect(location()).toBe("/dashboard/insights/p1/topics?lens=short");
    expect(trackEvent).not.toHaveBeenCalledWith(
      Events.insightsHubTabChanged,
      expect.anything(),
    );
  });

  it("sends a topic page link to Reports while the flag is off", () => {
    setTopicsTabOverride(false);
    renderHub("/dashboard/insights/p1/topics/short/t1?example=u1");
    expect(location()).toBe("/dashboard/insights/p1/reports?example=u1");
    expect(state.mounted).toEqual(["reports"]);
  });

  it("sends Topics links to Reports while the flag is off", () => {
    setTopicsTabOverride(false);
    renderHub("/dashboard/insights/p1/topics?lens=short");
    expect(location()).toBe("/dashboard/insights/p1/reports?lens=short");
    expect(state.mounted).toEqual(["reports"]);
    const tabs = within(tabRow()).getAllByRole("button");
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Ask",
      "Insights",
    ]);
  });

  it("gives voice projects Topics, Ask and Reports, opening on Topics", () => {
    setTopicsTabOverride(true);
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1");
    expect(location()).toBe("/dashboard/insights/p1/topics");
    expect(state.mounted).toEqual(["topics"]);
    const tabs = within(tabRow()).getAllByRole("button");
    expect(tabs.map((tab) => tab.getAttribute("aria-label"))).toEqual([
      "Topics",
      "Ask",
      "Insights",
    ]);
  });

  it("keeps a voice project's Reports link on Reports", () => {
    setTopicsTabOverride(true);
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1/reports?report=r1");
    expect(location()).toBe("/dashboard/insights/p1/reports?report=r1");
    expect(state.mounted).toEqual(["reports"]);
  });

  it("carries a topic page's period and filters back through the Topics tab", () => {
    setTopicsTabOverride(true);
    const now = Date.now();
    const search = new URLSearchParams({
      source: "live",
      measure: "resolution_rate",
      start: new Date(now - 7 * 86400000).toISOString(),
      end: new Date(now).toISOString(),
      compare: "prev7",
      cohort: "c1",
    });
    renderHub(`/dashboard/insights/p1/topics/want/t1?${search}`);
    expect(state.mounted).toEqual(["topic"]);
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Topics" }));
    expect(location()).toBe(
      "/dashboard/insights/p1/topics?lens=want&days=7&cohort=c1",
    );
    expect(state.mounted).toEqual(["topic", "topics"]);
  });

  it("keeps a topic page's ?days, and by its dates a period Topics does not offer", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics/want/t1?days=14");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Topics" }));
    expect(location()).toBe("/dashboard/insights/p1/topics?lens=want&days=14");
    cleanup();
    const odd = new URLSearchParams({
      start: "2026-12-01T00:00:00.000Z",
      end: "2026-12-04T00:00:00.000Z",
    });
    renderHub(`/dashboard/insights/p1/topics/want/t1?${odd}`);
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Topics" }));
    expect(location()).toBe(`/dashboard/insights/p1/topics?lens=want&${odd}`);
  });

  it("does not carry a topic page's filters to another tab", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics/want/t1?cohort=c1&days=7");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
  });

  it("leaves ?state=empty to the Topics tab, which previews its own", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/topics?state=empty");
    expect(location()).toBe("/dashboard/insights/p1/topics?state=empty");
    expect(state.mounted).toEqual(["topics"]);
  });

  it.each([
    ["Topics", "What's happening?"],
    ["Ask", "Is this happening?"],
    ["Insights", "Why is it happening?"],
  ])(
    "gives the %s tab its question as a tooltip, keeping its name",
    async (name, question) => {
      setTopicsTabOverride(true);
      renderHub("/dashboard/insights/p1/ask");
      const tab = within(tabRow()).getByRole("button", { name });
      await userEvent.hover(tab);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(question);
      expect(tab).toHaveAccessibleName(name);
    },
  );
});

// With Topics on, the ⓘ beside the title opens "How they fit together".
describe("the hub's How they fit together popover", () => {
  const NAME = "How they fit together";
  // While the popover is open the page behind it is aria-hidden.
  const infoButton = () =>
    screen.getByRole("button", { name: NAME, hidden: true });
  const fit = () => screen.getByRole("dialog", { name: NAME });
  const linksIn = (dialog) =>
    within(dialog)
      .getAllByRole("link")
      .map((link) => [
        link.getAttribute("aria-label"),
        link.getAttribute("href"),
      ]);

  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setTopicsTabOverride(null);
    setTopicsExploreOverride(null);
    setTopicsLiveOverride(null);
  });

  it("keeps the Ask and Insights tooltip, with no popover button, while the topicsTab flag is off", () => {
    setTopicsTabOverride(false);
    tooltipSpy.mockClear();
    renderHub("/dashboard/insights/p1/reports");
    expect(screen.queryByRole("button", { name: NAME })).toBeNull();
    expect(tooltipSpy).toHaveBeenCalledWith(
      "The Ask tab answers one question for every row. The Insights tab finds patterns in a sample.",
    );
  });

  it("opens on click with a link to each tab and the hand-offs", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/ask");
    expect(infoButton()).toHaveAttribute("aria-expanded", "false");
    expect(infoButton()).toHaveAttribute("aria-haspopup", "dialog");
    fireEvent.click(infoButton());

    const dialog = fit();
    expect(infoButton()).toHaveAttribute("aria-expanded", "true");
    expect(linksIn(dialog)).toEqual([
      ["Topics, What's happening?", "/dashboard/insights/p1/topics"],
      ["Ask, Is this happening?", "/dashboard/insights/p1/ask"],
      ["Insights, Why is it happening?", "/dashboard/insights/p1/reports"],
    ]);
    expect(within(dialog).getByRole("link", { name: /^Ask/ })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(
      within(dialog).getByText("Your yes/no question, every session"),
    ).toBeInTheDocument();
    const handOffs = within(
      within(dialog).getByRole("list", { name: "Hand-offs" }),
    ).getAllByRole("listitem");
    expect(handOffs).toHaveLength(3);
    expect(handOffs[0]).toHaveTextContent("Topics to Ask");
    expect(handOffs[0]).toHaveTextContent(
      "check one thing in every session of this topic",
    );
    expect(handOffs[1]).toHaveTextContent("Topics to Insights");
    expect(handOffs[1]).toHaveTextContent("explain this topic");
    expect(handOffs[2]).toHaveTextContent("Ask / Insights to Topics");
    expect(handOffs[2]).toHaveTextContent("track as a topic");
    // No cost line while the project's prices are unread.
    expect(within(dialog).queryByText(/Credits/)).toBeNull();
    // How Topics counts is for the Topics tab only.
    expect(
      within(dialog).queryByRole("heading", { name: /^How Topics counts/ }),
    ).toBeNull();
  });

  it("opens a tab from its link, records the change and closes", async () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/ask");
    vi.mocked(trackEvent).mockClear();
    fireEvent.click(infoButton());
    fireEvent.click(within(fit()).getByRole("link", { name: /^Insights/ }));
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(eventCalls(Events.insightsHubTabChanged)).toEqual([
      [
        Events.insightsHubTabChanged,
        { project_id: "p1", from_tab: "ask", to_tab: "reports" },
      ],
    ]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("keeps the open tab's URL when its own link is picked", async () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/reports?report=r1");
    fireEvent.click(infoButton());
    fireEvent.click(within(fit()).getByRole("link", { name: /^Insights/ }));
    expect(location()).toBe("/dashboard/insights/p1/reports?report=r1");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("links the open tab to the page as it stands, report and all", () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/reports?report=r1#summary");
    fireEvent.click(infoButton());
    expect(linksIn(fit())).toEqual([
      ["Topics, What's happening?", "/dashboard/insights/p1/topics"],
      ["Ask, Is this happening?", "/dashboard/insights/p1/ask"],
      [
        "Insights, Why is it happening?",
        "/dashboard/insights/p1/reports?report=r1#summary",
      ],
    ]);
  });

  it("marks a link whose feature the organization does not have", () => {
    setTopicsTabOverride(true);
    state.denied = new Set([CAPABILITY.INSIGHTS]);
    renderHub("/dashboard/insights/p1/ask");
    fireEvent.click(infoButton());
    const dialog = fit();
    const reports = within(dialog).getByRole("link", {
      name: "Insights, Why is it happening?, Enterprise feature",
    });
    // Still a link, as the marked tab is still a tab: it opens onto the gate.
    expect(reports).toHaveAttribute("href", "/dashboard/insights/p1/reports");
    expect(
      within(reports).getByRole("img", { name: "Enterprise feature" }),
    ).toBeInTheDocument();
    const ask = within(dialog).getByRole("link", {
      name: "Ask, Is this happening?",
    });
    expect(
      within(ask).queryByRole("img", { name: "Enterprise feature" }),
    ).toBeNull();
  });

  it.each([
    ["Cmd", { metaKey: true }],
    ["Ctrl", { ctrlKey: true }],
    ["Shift", { shiftKey: true }],
  ])("leaves a %s-click on a link to the browser", (_label, init) => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/ask");
    fireEvent.click(infoButton());
    vi.mocked(trackEvent).mockClear();
    const link = within(fit()).getByRole("link", { name: /^Insights/ });
    // Read last, then cancelled, so jsdom does not try to follow the link.
    let prevented;
    const record = (event) => {
      prevented = event.defaultPrevented;
      event.preventDefault();
    };
    window.addEventListener("click", record);
    try {
      fireEvent.click(link, init);
    } finally {
      window.removeEventListener("click", record);
    }
    expect(prevented).toBe(false);
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(fit()).toBeInTheDocument();
    expect(eventCalls(Events.insightsHubTabChanged)).toEqual([]);
  });

  it("opens from the keyboard, holds focus inside, closes on Escape and returns focus", async () => {
    setTopicsTabOverride(true);
    const user = userEvent.setup();
    renderHub("/dashboard/insights/p1/reports");
    await user.tab();
    expect(infoButton()).toHaveFocus();
    await user.keyboard("{Enter}");
    const dialog = fit();
    await waitFor(() =>
      expect(dialog).toContainElement(document.activeElement),
    );

    // Tab and Shift+Tab wrap between the first control, the Close button
    // beside the title, and the last link.
    const links = within(dialog).getAllByRole("link");
    const first = within(dialog).getByRole("button", { name: "Close" });
    const last = links[links.length - 1];
    await user.tab();
    expect(first).toHaveFocus();
    await user.tab({ shift: true });
    expect(last).toHaveFocus();
    await user.tab();
    expect(first).toHaveFocus();
    expect(dialog).toContainElement(document.activeElement);

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(infoButton()).toHaveFocus());
    expect(infoButton()).toHaveAttribute("aria-expanded", "false");
  });

  it("closes from its Close button and returns focus", async () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/reports");
    infoButton().focus();
    fireEvent.click(infoButton());
    fireEvent.click(within(fit()).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(infoButton()).toHaveFocus());
    expect(location()).toBe("/dashboard/insights/p1/reports");
  });

  it("closes on Escape pressed inside it", async () => {
    setTopicsTabOverride(true);
    renderHub("/dashboard/insights/p1/reports");
    infoButton().focus();
    fireEvent.click(infoButton());
    fireEvent.keyDown(fit(), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(infoButton()).toHaveFocus());
  });

  it("shows a voice project all three tabs and all three hand-offs", () => {
    setTopicsTabOverride(true);
    state.details.p1 = loaded("simulator");
    renderHub("/dashboard/insights/p1/ask");
    fireEvent.click(infoButton());
    const dialog = fit();
    expect(linksIn(dialog)).toEqual([
      ["Topics, What's happening?", "/dashboard/insights/p1/topics"],
      ["Ask, Is this happening?", "/dashboard/insights/p1/ask"],
      ["Insights, Why is it happening?", "/dashboard/insights/p1/reports"],
    ]);
    const handOffs = within(
      within(dialog).getByRole("list", { name: "Hand-offs" }),
    ).getAllByRole("listitem");
    expect(handOffs).toHaveLength(3);
    expect(handOffs[0]).toHaveTextContent("Topics to Ask");
    expect(handOffs[1]).toHaveTextContent("Topics to Insights");
    expect(handOffs[2]).toHaveTextContent("Ask / Insights to Topics");
  });

  describe("on a project's Topics tab", () => {
    // A live project's settings: three groupings, plus a map-only lens and
    // a lens turned off, which are left out.
    const LIVE_CONFIG = {
      project_id: "p1",
      status: "live",
      unit_label: { one: "session", many: "sessions" },
      coverage: { sessions_sorted: 184230, sessions_total: 184230 },
      lenses: [
        { id: "want", name: "What users want", enabled: true, map_only: false },
        { id: "short", name: "Where AI falls short", enabled: true },
        { id: "feel", name: "How users feel", enabled: true },
        { id: "map", name: "Map", enabled: true, map_only: true },
        { id: "refund", name: "Refund reason", enabled: false },
      ],
      topics_per_lens: { want: 14, short: 9, feel: 4, map: 50, refund: 7 },
      readiness_s: 600,
      review_count: 3,
    };
    const how = (dialog) =>
      within(dialog).queryByRole("region", { name: "How Topics counts Alpha" });

    it("says how Topics counts the project, from its settings", () => {
      setTopicsTabOverride(true);
      state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
      renderHub("/dashboard/insights/p1/topics");
      fireEvent.click(infoButton());
      const dialog = fit();
      const section = how(dialog);
      expect(
        within(section).getByRole("heading", {
          name: "How Topics counts Alpha",
        }),
      ).toBeInTheDocument();
      expect(within(section).getByText("184,230")).toBeInTheDocument();
      expect(
        within(section).getByText("sessions read this week"),
      ).toBeInTheDocument();
      // One summary per session for each of the three groupings.
      expect(within(section).getByText("552,690")).toBeInTheDocument();
      expect(
        within(section).getByText(
          "one-line summaries: one per session for each of the 3 groupings",
        ),
      ).toBeInTheDocument();
      expect(within(section).getByText("27")).toBeInTheDocument();
      expect(
        within(section).getByText(
          "14 in What users want, 9 in Where AI falls short, 4 in How users feel",
        ),
      ).toBeInTheDocument();
      expect(within(section).getByText("~10 min")).toBeInTheDocument();
      expect(
        within(section).getByText(
          "3 groupings on · 3 new topics waiting in Review new topics",
        ),
      ).toBeInTheDocument();
      expect(
        within(section).getByRole("button", { name: "Open Settings" }),
      ).toBeInTheDocument();
      // Still no cost line.
      expect(within(dialog).queryByText(/Credits/)).toBeNull();
    });

    it("opens Topics with its settings from Open Settings", async () => {
      setTopicsTabOverride(true);
      state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
      renderHub("/dashboard/insights/p1/topics");
      fireEvent.click(infoButton());
      fireEvent.click(
        within(how(fit())).getByRole("button", { name: "Open Settings" }),
      );
      expect(location()).toBe("/dashboard/insights/p1/topics?settings=1");
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    });

    it("is left out on the Ask tab", () => {
      setTopicsTabOverride(true);
      state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
      renderHub("/dashboard/insights/p1/ask");
      fireEvent.click(infoButton());
      expect(how(fit())).toBeNull();
    });

    it.each([
      ["loading", { data: undefined, isLoading: true, isError: false }],
      ["failed", { data: undefined, isLoading: false, isError: true }],
      ["off", { data: { ...LIVE_CONFIG, status: "off" }, isLoading: false }],
    ])("is left out while the settings read is %s", (_label, read) => {
      setTopicsTabOverride(true);
      state.topicsConfig = read;
      renderHub("/dashboard/insights/p1/topics");
      fireEvent.click(infoButton());
      expect(how(fit())).toBeNull();
      expect(within(fit()).getAllByRole("link")).toHaveLength(3);
    });
  });
});
