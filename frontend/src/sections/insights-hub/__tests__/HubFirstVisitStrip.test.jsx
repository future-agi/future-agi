import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useSearchParams,
} from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  details: {},
  projects: { data: [], isLoading: false, isError: false },
  auth: { user: { id: "u1" }, authenticated: true },
}));

// The Topics pick page's All projects read: none live here.
vi.mock("src/sections/topics/explore/live/customize/customizeApi", () => ({
  useOrgOverview: () => ({ data: undefined }),
}));
// The header's change badge read (WhyEntry tests cover it).
vi.mock("src/sections/topics/why/whyEntry", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangesSummary: () => ({ data: undefined }),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: (id) =>
    state.details[id] ?? {
      data: undefined,
      error: null,
      isError: false,
      refetch: vi.fn(),
    },
}));
// One fixture of catalog rows for both hooks, as they share one query: the
// pick page reads the catalog, the header's picker the list.
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectCatalog: () => state.projects,
  useObserveProjectList: () => ({
    ...state.projects,
    data: state.projects.data?.map((p) => ({ value: p.id, label: p.name })),
  }),
}));
// Reports' early reads are covered in insightsPrefetch.test.
vi.mock("src/sections/projects/Insights/insightsPrefetch", () => ({
  useEarlyReportsRead: () => {},
}));
// The header's picker toasts the project it opens.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => ({ allowed: true }),
  useFeatureDenied: () => false,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1", isReady: true }),
}));
vi.mock("src/components/loading-screen", () => ({
  LoadingScreen: () => <div>loading</div>,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => state.auth,
}));
// The pick page's cards measure nothing here (PickProject.test covers it).
vi.mock("../orgHeadlines", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrgHeadlines: () => ({ data: undefined }),
}));

import { Events, trackEvent } from "src/utils/Mixpanel";
import InsightsHubPage from "../InsightsHubPage";
import PickProject from "../PickProject";
import {
  HUB_STRIP_HIDE_TIP,
  resetHubFirstVisitStrip,
  retireHubFirstVisitStrip,
} from "../hubStripMemory";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";

const theme = createTheme({ palette: palette("light") });
const STRIP = "How the Topics, Ask and Insights tabs fit together";
const seenKey = (userId) => `insights-hub-strip-seen:${userId}`;

// The router's navigate, for moves the hub's own controls don't make.
let routerNavigate;
function LocationProbe() {
  const { pathname, search } = useLocation();
  routerNavigate = useNavigate();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

// Like the Reports tab: "New report" opens the composer in the query
// string, on the same pathname.
function ReportsTab() {
  const [, setSearchParams] = useSearchParams();
  return (
    <>
      <div>reports page</div>
      <button
        type="button"
        onClick={() => setSearchParams({ new: "1", tab: "insights" })}
      >
        New report
      </button>
    </>
  );
}

const hubTree = (url) => (
  <HelmetProvider>
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route
            path="/dashboard/insights/topics"
            element={<PickProject tab="topics" />}
          />
          <Route
            path="/dashboard/insights/:observeId"
            element={<InsightsHubPage />}
          >
            <Route path="topics" element={<div>topics page</div>} />
            <Route path="ask" element={<div>ask page</div>} />
            <Route path="reports" element={<ReportsTab />} />
          </Route>
        </Routes>
        <LocationProbe />
      </MemoryRouter>
    </ThemeProvider>
  </HelmetProvider>
);
const renderHub = (url) => render(hubTree(url));

const location = () => screen.getByTestId("location").textContent;
const navigateTo = (to, options) =>
  act(() => {
    routerNavigate(to, options);
  });
const strip = () => screen.queryByRole("note", { name: STRIP });
const tabRow = () => screen.getByRole("navigation", { name: "Insights tabs" });
const clickTab = (name) =>
  fireEvent.click(within(tabRow()).getByRole("button", { name }));
const loaded = () => ({
  data: { id: "p1", name: "Alpha", source: "observe" },
  error: null,
  isError: false,
  refetch: vi.fn(),
});
const eventCalls = (event) =>
  vi.mocked(trackEvent).mock.calls.filter(([name]) => name === event);

// The words a viewer reads in an element, text node by text node.
const visibleWords = (element) => {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const words = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    words.push(...node.textContent.split(/\s+/).filter(Boolean));
  }
  return words;
};

beforeEach(() => {
  state.details = { p1: loaded() };
  state.projects = {
    data: [{ id: "p1", name: "Alpha" }],
    isLoading: false,
    isError: false,
  };
  state.auth = { user: { id: "u1" }, authenticated: true };
  vi.mocked(trackEvent).mockClear();
  window.localStorage.clear();
  resetHubFirstVisitStrip();
  setTopicsTabOverride(true);
});

afterEach(() => {
  // Unmount first, so no mounted flag listener updates state outside act().
  cleanup();
  setTopicsTabOverride(null);
  window.localStorage.clear();
});

describe("the hub's first-visit strip", () => {
  it("shows on the first visit and records it for this user", () => {
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeInTheDocument();
    expect(window.localStorage.getItem(seenKey("u1"))).toBe("1");
  });

  it("does not show again on a later visit, even after a reload", () => {
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeInTheDocument();
    cleanup();
    // A reload forgets the page's memory; only storage remembers the visit.
    resetHubFirstVisitStrip();
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeNull();
  });

  it("shows once for each user of the browser", () => {
    renderHub("/dashboard/insights/p1/ask");
    cleanup();
    resetHubFirstVisitStrip();
    state.auth = { user: { id: "u2" }, authenticated: true };
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeInTheDocument();
    expect(window.localStorage.getItem(seenKey("u2"))).toBe("1");
    // The first user's visit is still remembered.
    expect(window.localStorage.getItem(seenKey("u1"))).toBe("1");
    cleanup();
    resetHubFirstVisitStrip();
    state.auth = { user: { id: "u1" }, authenticated: true };
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeNull();
  });

  it("sits between the header and the tab row", () => {
    renderHub("/dashboard/insights/p1/ask");
    const header = screen.getByRole("button", {
      name: "How they fit together",
    });
    expect(
      header.compareDocumentPosition(strip()) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      strip().compareDocumentPosition(tabRow()) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("hides on its close button, which names the way back", async () => {
    renderHub("/dashboard/insights/p1/ask");
    const hide = within(strip()).getByRole("button", { name: "Hide" });
    fireEvent.mouseOver(hide);
    expect(await screen.findByText(HUB_STRIP_HIDE_TIP)).toBeInTheDocument();
    expect(HUB_STRIP_HIDE_TIP).toBe("Hide. The ⓘ by the title brings it back.");

    vi.mocked(trackEvent).mockClear();
    fireEvent.click(hide);
    expect(strip()).toBeNull();
    expect(trackEvent).not.toHaveBeenCalled();
    // Focus lands on the way back rather than on the page.
    expect(document.activeElement).toBe(
      screen.getByRole("button", { name: "How they fit together" }),
    );
    // Back on the same page, it stays hidden.
    clickTab("Insights");
    clickTab("Ask");
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(strip()).toBeNull();
  });

  it("retires on a pathname change and stays gone on the way back", () => {
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeInTheDocument();
    clickTab("Insights");
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(strip()).toBeNull();
    clickTab("Ask");
    expect(strip()).toBeNull();
  });

  it("retires when a new report opens on the same pathname, and stays gone on Back", () => {
    renderHub("/dashboard/insights/p1/reports");
    expect(strip()).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "New report" }));
    expect(location()).toBe(
      "/dashboard/insights/p1/reports?new=1&tab=insights",
    );
    expect(strip()).toBeNull();
    navigateTo(-1);
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(strip()).toBeNull();
  });

  it("stays while the tab settles its URL in place, then retires on another report", () => {
    renderHub("/dashboard/insights/p1/reports");
    // As the Reports tab does when it opens the latest report.
    navigateTo("/dashboard/insights/p1/reports?report=r1&tab=insights", {
      replace: true,
    });
    expect(location()).toBe(
      "/dashboard/insights/p1/reports?report=r1&tab=insights",
    );
    expect(strip()).toBeInTheDocument();
    navigateTo("/dashboard/insights/p1/reports?report=r2&tab=insights");
    expect(location()).toBe(
      "/dashboard/insights/p1/reports?report=r2&tab=insights",
    );
    expect(strip()).toBeNull();
  });

  // Starting a run replaces ?new=1 with ?run=… on the same pathname: the
  // viewer's own move, so the strip retires, where a page settling its URL
  // keeps it (above).
  it("retires when the viewer's own action replaces the URL in place", () => {
    renderHub("/dashboard/insights/p1/ask?new=1");
    expect(strip()).toBeInTheDocument();
    act(() => {
      retireHubFirstVisitStrip();
    });
    navigateTo("/dashboard/insights/p1/ask?run=t1", { replace: true });
    expect(location()).toBe("/dashboard/insights/p1/ask?run=t1");
    expect(strip()).toBeNull();
    navigateTo("/dashboard/insights/p1/ask?run=t2");
    expect(strip()).toBeNull();
  });

  it("shows once per page load when storage is blocked", () => {
    const blocked = () => {
      throw new Error("storage blocked");
    };
    const getItem = vi
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(blocked);
    const setItem = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(blocked);
    try {
      renderHub("/dashboard/insights/p1/ask");
      expect(strip()).toBeInTheDocument();
      cleanup();
      // Same page load: the hub opened again does not bring it back.
      renderHub("/dashboard/insights/p1/ask");
      expect(strip()).toBeNull();
      cleanup();
      // A reload has nothing to read, so it shows once more.
      resetHubFirstVisitStrip();
      renderHub("/dashboard/insights/p1/ask");
      expect(strip()).toBeInTheDocument();
    } finally {
      getItem.mockRestore();
      setItem.mockRestore();
    }
  });

  it("shows three compact columns with no hand-off list", () => {
    renderHub("/dashboard/insights/p1/ask");
    const note = strip();
    const links = within(note).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("aria-label"))).toEqual([
      "Topics, What's happening?",
      "Ask, Is this happening?",
      "Insights, Why is it happening?",
    ]);
    // On a project's page each one is live, to that project's tab.
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/dashboard/insights/p1/topics",
      "/dashboard/insights/p1/ask",
      "/dashboard/insights/p1/reports",
    ]);
    links.forEach((link) => {
      expect(link).not.toHaveAttribute("aria-disabled");
    });
    expect(within(note).queryByRole("list", { name: "Hand-offs" })).toBeNull();
    expect(
      within(note).queryByText("Your yes/no question, every session"),
    ).toBeNull();
  });

  // The design moves each column's one-line description into its tooltip.
  it("gives each column its description as its tooltip", async () => {
    renderHub("/dashboard/insights/p1/ask");
    const link = within(strip()).getByRole("link", {
      name: "Ask, Is this happening?",
    });
    fireEvent.mouseOver(link);
    expect(
      await screen.findByText("Your yes/no question, every session"),
    ).toBeInTheDocument();
  });

  it("stays within its word budget", () => {
    renderHub("/dashboard/insights/p1/ask");
    const note = strip();
    expect(visibleWords(note).length).toBeLessThanOrEqual(12);
    within(note)
      .getAllByRole("link")
      .forEach((link) => {
        expect(visibleWords(link).length).toBeLessThanOrEqual(5);
      });
    expect(HUB_STRIP_HIDE_TIP.split(/\s+/).length).toBeLessThanOrEqual(9);
  });

  it("is not shown, and records nothing, with the topicsTab flag off", () => {
    setTopicsTabOverride(false);
    renderHub("/dashboard/insights/p1/ask");
    expect(screen.getByText("ask page")).toBeInTheDocument();
    expect(strip()).toBeNull();
    expect(window.localStorage.getItem(seenKey("u1"))).toBeNull();
  });

  it("shows a voice project its three tabs, Topics, Ask and Insights", () => {
    state.details.p1 = {
      ...loaded(),
      data: { id: "p1", name: "Alpha", source: "simulator" },
    };
    renderHub("/dashboard/insights/p1/ask");
    expect(screen.getByText("ask page")).toBeInTheDocument();
    const links = within(strip()).getAllByRole("link");
    expect(
      links.map((link) => [
        link.getAttribute("aria-label"),
        link.getAttribute("href"),
      ]),
    ).toEqual([
      ["Topics, What's happening?", "/dashboard/insights/p1/topics"],
      ["Ask, Is this happening?", "/dashboard/insights/p1/ask"],
      ["Insights, Why is it happening?", "/dashboard/insights/p1/reports"],
    ]);
    expect(window.localStorage.getItem(seenKey("u1"))).toBe("1");
  });

  it("is not shown with no signed-in user", () => {
    state.auth = { user: {}, authenticated: false };
    renderHub("/dashboard/insights/p1/ask");
    expect(strip()).toBeNull();
    const keys = Array.from({ length: window.localStorage.length }, (_, i) =>
      window.localStorage.key(i),
    );
    const seen = keys.filter((key) => key.startsWith("insights-hub-strip"));
    expect(seen).toEqual([]);
  });

  it("opens a tab from a column through the tab row's handler", () => {
    renderHub("/dashboard/insights/p1/ask");
    fireEvent.click(within(strip()).getByRole("link", { name: /^Insights/ }));
    expect(location()).toBe("/dashboard/insights/p1/reports");
    expect(eventCalls(Events.insightsHubTabChanged)).toEqual([
      [
        Events.insightsHubTabChanged,
        { project_id: "p1", from_tab: "ask", to_tab: "reports" },
      ],
    ]);
    expect(strip()).toBeNull();
  });

  it("waits for the project to load and the tab to open before showing", () => {
    delete state.details.p1;
    const { rerender } = renderHub("/dashboard/insights/p1");
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(strip()).toBeNull();
    expect(window.localStorage.getItem(seenKey("u1"))).toBeNull();

    state.details.p1 = loaded();
    rerender(hubTree("/dashboard/insights/p1"));
    expect(location()).toBe("/dashboard/insights/p1/topics");
    expect(strip()).toBeInTheDocument();
  });

  // The design shows it on whichever hub screen comes first, the pick page
  // included (it waited for the first project screen before): each column
  // opens its tab's page, and picking a project retires it.
  it("shows on the pick page when it comes first, then retires on the project picked", () => {
    renderHub("/dashboard/insights/topics");
    expect(screen.getByText("Pick a project")).toBeInTheDocument();
    expect(strip()).toBeInTheDocument();
    const links = within(strip()).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/dashboard/insights/topics",
      "/dashboard/insights/ask",
      "/dashboard/insights/reports",
    ]);
    links.forEach((link) => {
      expect(link).not.toHaveAttribute("aria-disabled");
    });
    expect(window.localStorage.getItem(seenKey("u1"))).toBe("1");

    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    fireEvent.click(screen.getByRole("option", { name: "Alpha" }));
    expect(location()).toBe("/dashboard/insights/p1/topics");
    expect(screen.getByText("topics page")).toBeInTheDocument();
    expect(strip()).toBeNull();

    // Back on the picker it does not show again.
    navigateTo(-1);
    expect(location()).toBe("/dashboard/insights/topics");
    expect(screen.getByText("Pick a project")).toBeInTheDocument();
    expect(strip()).toBeNull();
  });

  it.each([
    ["while projects load", { data: undefined, isLoading: true }],
    ["when projects fail to load", { data: undefined, isError: true }],
    ["with no projects", { data: [] }],
  ])("is not shown, and records nothing, on the pick page %s", (_, list) => {
    state.projects = {
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
      ...list,
    };
    renderHub("/dashboard/insights/topics");
    expect(strip()).toBeNull();
    expect(window.localStorage.getItem(seenKey("u1"))).toBeNull();
  });
});
