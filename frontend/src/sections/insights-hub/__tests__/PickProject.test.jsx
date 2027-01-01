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
  recent: { runs: [], isLoading: false, isError: false, hidden: false },
  // Each project's headline measure (E21), and whether it was asked for.
  headlines: undefined,
  headlinesAsked: [],
  // The read is still out.
  headlinesLoading: false,
}));

// The read itself is in orgHeadlines.test.js.
vi.mock("../orgHeadlines", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrgHeadlines: (enabled) => {
    state.headlinesAsked.push(enabled);
    return {
      data: enabled ? state.headlines : undefined,
      isLoading: Boolean(enabled && state.headlinesLoading),
    };
  },
}));
// The All projects overview has its own tests (OrgOverview.test.jsx):
// with no project live here, the Topics pick page keeps its cards. A read
// already made (state.org) is returned whether or not it is asked for, as
// a cached query is.
vi.mock("src/sections/topics/explore/live/customize/customizeApi", () => ({
  useOrgOverview: () => state.org ?? { data: undefined },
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
  useFeatureDenied: () => false,
  useFeatureAllowed: () => ({
    allowed: state.insightsAllowed !== false,
    reasonCode: null,
    isLoading: Boolean(state.capabilitiesLoading),
    isError: false,
  }),
}));
// The card's own read and states are in RecentQuestions.test.jsx.
vi.mock("../recentQuestions.js", async (importOriginal) => ({
  ...(await importOriginal()),
  useRecentQuestions: (options) => {
    state.recentAsked.push(options?.enabled ?? true);
    return state.recent;
  },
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

import { enqueueSnackbar } from "notistack";
import { Events, trackEvent } from "src/utils/Mixpanel";
import PickProject from "../PickProject";
import InsightsHubLanding from "../InsightsHubLanding";
import { recentRun } from "../recentQuestions.js";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";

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
const NOW = new Date("2026-12-07T12:00:00Z");
// The server sends null activity when it could not read it, and 0 for a
// project with no traces in the window.
const project = (id, name, activity = {}) => ({
  id,
  name,
  last_30_days_vol: null,
  daily_volume: null,
  last_active: null,
  ...activity,
});
const card = (name) =>
  within(screen.getByRole("list", { name: "Projects" })).getByRole("link", {
    name,
  });

beforeEach(() => {
  state.projects = {
    data: [
      project("p1", "Alpha", {
        last_30_days_vol: 1234,
        daily_volume: [...Array(29).fill(0), 1234],
        last_active: "2026-12-07T09:00:00Z",
      }),
      project("p2", "Beta"),
      project("p3", "Gamma", {
        last_30_days_vol: 0,
        daily_volume: Array(30).fill(0),
      }),
    ],
    isLoading: false,
    isError: false,
    refetch,
  };
  state.workspace = { currentWorkspaceId: "ws-1", isReady: true };
  state.recent = { runs: [], isLoading: false, isError: false, hidden: false };
  state.recentAsked = [];
  state.headlines = undefined;
  state.headlinesAsked = [];
  state.headlinesLoading = false;
  state.org = undefined;
  state.insightsAllowed = true;
  state.capabilitiesLoading = false;
  refetch.mockClear();
  vi.mocked(trackEvent).mockClear();
  vi.mocked(enqueueSnackbar).mockClear();
  window.localStorage.clear();
});

afterEach(() => {
  vi.useRealTimers();
  window.localStorage.clear();
});

describe("PickProject", () => {
  // Recent questions is read beside the project list, not once it lands.
  it("reads Ask's recent questions while the projects still load", () => {
    state.projects = { data: undefined, isLoading: true, isError: false };
    renderAt("/dashboard/insights/ask");
    expect(state.recentAsked).toContain(true);
  });

  it("reads no recent questions on the Reports pick page", () => {
    renderAt("/dashboard/insights/reports");
    expect(state.recentAsked).toEqual([]);
  });

  it("asks for a project and opens the tab for the one picked", () => {
    renderAt("/dashboard/insights/ask");
    expect(screen.getByText("Pick a project")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    fireEvent.click(screen.getByRole("option", { name: "Alpha" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Switched to Alpha. Everything on this page now uses its data.",
      { variant: "info" },
    );
  });

  it("shows a card per project with its 30-day count and last activity", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
    renderAt("/dashboard/insights/reports");
    expect(
      screen.getByRole("heading", { name: "Pick a project" }),
    ).toBeInTheDocument();
    const cards = within(
      screen.getByRole("list", { name: "Projects" }),
    ).getAllByRole("link");
    expect(cards.map((link) => link.getAttribute("aria-label"))).toEqual([
      "Alpha",
      "Beta",
      "Gamma",
    ]);
    const alpha = card("Alpha");
    expect(within(alpha).getByText("1,234")).toBeInTheDocument();
    expect(
      within(alpha).getByText("Active about 3 hours ago"),
    ).toBeInTheDocument();
    // No trace in the window is a real zero, not a missing count.
    const gamma = card("Gamma");
    expect(within(gamma).getByText("0")).toBeInTheDocument();
    expect(within(gamma).getByText("No recent traces")).toBeInTheDocument();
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

  it("tags each card with the project's kind, outside the card's name", () => {
    state.projects.data[0] = { ...state.projects.data[0], kind: "chat" };
    state.projects.data[1] = {
      ...state.projects.data[1],
      source: "simulator",
      kind: "voice",
    };
    state.projects.data[2] = { ...state.projects.data[2], kind: "agent" };
    renderAt("/dashboard/insights/reports");
    for (const [name, kind] of [
      ["Alpha", "Chat"],
      ["Beta", "Voice"],
      ["Gamma", "Agent"],
    ]) {
      expect(within(card(name)).getByText(kind)).toHaveAttribute(
        "aria-hidden",
        "true",
      );
      expect(card(name)).toHaveAttribute("aria-label", name);
      expect(card(name)).toHaveAccessibleName(name);
    }
  });

  it("tags a simulator project Voice when the list gives no kind, and leaves the rest untagged", () => {
    state.projects.data[1] = { ...state.projects.data[1], source: "simulator" };
    renderAt("/dashboard/insights/reports");
    expect(within(card("Beta")).getByText("Voice")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    // No tag where the list does not say the kind.
    for (const word of ["Chat", "Agent", "Voice"]) {
      expect(within(card("Alpha")).queryByText(word)).toBeNull();
    }
  });

  it.each([
    ["ask", "Ask reads one project at a time"],
    ["reports", "The Insights tab reads one project at a time"],
  ])(
    "explains beside the heading that the %s tab reads one project at a time",
    async (tab, tip) => {
      renderAt(`/dashboard/insights/${tab}`);
      const info = screen.getByRole("img", { name: "About picking a project" });
      fireEvent.mouseOver(info);
      expect(await screen.findByText(tip)).toBeInTheDocument();
      // The heading keeps its own name.
      expect(
        screen.getByRole("heading", { name: "Pick a project" }),
      ).toBeInTheDocument();
    },
  );

  it("reads a trace in the current hour as this hour, not an hour ago", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-07T12:55:00Z"));
    state.projects.data[0].last_active = "2026-12-07T12:00:00Z";
    renderAt("/dashboard/insights/reports");
    expect(
      within(card("Alpha")).getByText("Active within the last hour"),
    ).toBeInTheDocument();
  });

  it("shows a dash, not zero, when a project's activity could not be read", () => {
    renderAt("/dashboard/insights/reports");
    const beta = card("Beta");
    // The count and the last activity.
    expect(within(beta).getAllByText("—")).toHaveLength(2);
    expect(within(beta).queryByText("0")).toBeNull();
  });

  it.each(["ask", "reports"])(
    "opens the %s tab for the card clicked and remembers the project",
    (tab) => {
      renderAt(`/dashboard/insights/${tab}`);
      expect(card("Beta")).toHaveAttribute(
        "href",
        `/dashboard/insights/p2/${tab}`,
      );
      fireEvent.click(card("Beta"));
      expect(location()).toBe(`/dashboard/insights/p2/${tab}`);
      expect(
        window.localStorage.getItem("insights-hub-last-project:ws-1"),
      ).toBe("p2");
    },
  );

  it("switches to the other tab's pick page", () => {
    renderAt("/dashboard/insights/ask");
    const tabs = screen.getByRole("navigation", { name: "Insights tabs" });
    fireEvent.click(within(tabs).getByRole("button", { name: "Insights" }));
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

describe("Recent questions on the pick pages", () => {
  beforeEach(() => {
    state.recent = {
      ...state.recent,
      runs: [
        recentRun({
          task_id: "t1",
          project_id: "p2",
          project_name: "Beta",
          name: "Instant eval · Was the issue resolved?",
          created_at: "2026-12-07T09:00:00Z",
          status: "completed",
          run_type: "historical",
          unit: "sessions",
          config_ids: ["c1"],
          questions: ["Was the issue resolved?"],
          counts: { c1: { Yes: 3, No: 1 } },
          answered: 4,
          pending: 0,
          answer_type: "yes_no",
          labels: ["Yes", "No"],
        }),
      ],
    };
  });

  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setTopicsTabOverride(null);
  });

  it("lists them under the project cards on the Ask pick page", () => {
    renderAt("/dashboard/insights/ask");
    expect(screen.getByRole("list", { name: "Projects" })).toBeInTheDocument();
    const list = screen.getByRole("list", { name: "Recent questions" });
    const [row] = within(list).getAllByRole("link");
    expect(row).toHaveAttribute(
      "href",
      "/dashboard/insights/p2/ask?run=t1&unit=sessions",
    );
    fireEvent.click(row);
    expect(location()).toBe("/dashboard/insights/p2/ask");
    expect(screen.getByText("project hub")).toBeInTheDocument();
  });

  it.each(["reports", "topics"])(
    "does not list them on the %s pick page",
    (tab) => {
      setTopicsTabOverride(true);
      renderAt(`/dashboard/insights/${tab}`);
      expect(location()).toBe(`/dashboard/insights/${tab}`);
      expect(
        screen.getByRole("list", { name: "Projects" }),
      ).toBeInTheDocument();
      expect(screen.queryByText("Recent questions")).toBeNull();
      expect(screen.queryByText("Was the issue resolved?")).toBeNull();
    },
  );
});

describe("InsightsHubLanding", () => {
  afterEach(() => {
    cleanup();
    setTopicsTabOverride(null);
  });

  it("opens the Topics pick page when no project is remembered", () => {
    renderAt("/dashboard/insights");
    expect(location()).toBe("/dashboard/insights/topics");
  });

  it("opens the Reports pick page when Topics is turned off", () => {
    setTopicsTabOverride(false);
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
    expect(location()).toBe("/dashboard/insights/topics");
  });
});

describe("the Topics pick page and landing, by the topicsTab flag", () => {
  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setTopicsTabOverride(null);
    vi.unstubAllGlobals();
  });

  it("sends the Topics pick page to the Reports one while the flag is off", () => {
    setTopicsTabOverride(false);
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
    ).toEqual(["Topics", "Ask", "Insights"]);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));
    fireEvent.click(screen.getByRole("option", { name: "Alpha" }));
    expect(location()).toBe("/dashboard/insights/p1/topics");
  });

  it("asks for a project on Ask and Reports though All projects was read on Topics", () => {
    setTopicsTabOverride(true);
    state.org = {
      data: { projects: [{ id: "p1", name: "Alpha", topics_live: true }] },
      isLoading: false,
      isError: false,
    };
    for (const tab of ["ask", "reports"]) {
      renderAt(`/dashboard/insights/${tab}`);
      expect(screen.getByText("Pick a project")).toBeInTheDocument();
      expect(card(/Alpha/)).toBeInTheDocument();
      cleanup();
    }
  });

  it("opens Ask from its own pick page, with its recent questions and inert pills, though All projects was read on Topics", async () => {
    setTopicsTabOverride(true);
    state.org = {
      data: { projects: [{ id: "p1", name: "Alpha", topics_live: true }] },
      isLoading: false,
      isError: false,
    };
    state.recent = {
      ...state.recent,
      runs: [
        recentRun({
          task_id: "t1",
          project_id: "p2",
          project_name: "Beta",
          name: "Instant eval · Was the issue resolved?",
          created_at: "2026-12-07T09:00:00Z",
          status: "completed",
          run_type: "historical",
          unit: "sessions",
          config_ids: ["c1"],
          questions: ["Was the issue resolved?"],
          counts: { c1: { Yes: 3, No: 1 } },
          answered: 4,
          pending: 0,
          answer_type: "yes_no",
          labels: ["Yes", "No"],
        }),
      ],
    };
    // A wide screen, where the header keeps its date and Filter pills.
    vi.stubGlobal("matchMedia", (query) => ({
      matches: query.includes("min-width: 1040px"),
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }));
    renderAt("/dashboard/insights/ask");
    expect(screen.queryByText("Biggest movers")).toBeNull();
    const alpha = card(/Alpha/);
    expect(alpha).toHaveAttribute("href", "/dashboard/insights/p1/ask");
    expect(
      screen.getByRole("list", { name: "Recent questions" }),
    ).toBeInTheDocument();
    // The pills stay in place, inert until a project is picked.
    const date = screen.getByText("Past 7D").closest("button");
    expect(date).toBeDisabled();
    expect(screen.getByText("Filter").closest("button")).toBeDisabled();
    fireEvent.mouseOver(date.parentElement);
    expect(await screen.findByText("Pick a project first")).toBeInTheDocument();
    fireEvent.click(alpha);
    expect(location()).toBe("/dashboard/insights/p1/ask");
  });

  it.each(["loading", "error", "empty"])(
    "previews the %s state on All projects in place of the overview",
    (preview) => {
      setTopicsTabOverride(true);
      state.org = {
        data: { projects: [{ id: "p1", name: "Alpha", topics_live: true }] },
        isLoading: false,
        isError: false,
      };
      renderAt(`/dashboard/insights/topics?state=${preview}`);
      expect(screen.queryByText("Biggest movers")).toBeNull();
      const shown = {
        loading: () => screen.getByText("loading"),
        error: () => screen.getByText("Could not load projects"),
        empty: () => screen.getByText("No projects yet"),
      };
      expect(shown[preview]()).toBeInTheDocument();
    },
  );

  it("says beside the heading that Topics reads one project at a time, and that All projects opens this page", async () => {
    setTopicsTabOverride(true);
    renderAt("/dashboard/insights/topics");
    // The project menu reads All projects here, as this is where it leads.
    expect(screen.getByRole("combobox", { name: "Project" })).toHaveValue(
      "All projects",
    );
    fireEvent.mouseOver(
      screen.getByRole("img", { name: "About picking a project" }),
    );
    expect(
      await screen.findByText(
        "Topics reads one project at a time. All projects opens this page, where you pick one.",
      ),
    ).toBeInTheDocument();
  });

  it("lands on the Topics pick page with the flag on and no remembered project", () => {
    setTopicsTabOverride(true);
    renderAt("/dashboard/insights");
    expect(location()).toBe("/dashboard/insights/topics");
  });

  // As in the design (goHubTab), a column opens its tab on All projects too:
  // Ask and Reports then ask for a project there.
  it("opens each tab from How they fit together on All projects", async () => {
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
      "Insights, Why is it happening?",
    ]);
    links.forEach((link) => expect(link).not.toHaveAttribute("aria-disabled"));
    expect(links[1]).toHaveAttribute("href", "/dashboard/insights/ask");
    expect(links[2]).toHaveAttribute("href", "/dashboard/insights/reports");
    // How Topics counts needs a project: none on the pick page.
    expect(
      within(dialog).queryByRole("heading", { name: /^How Topics counts/ }),
    ).toBeNull();
    fireEvent.mouseOver(links[2]);
    expect(
      await screen.findByText("Open the Insights tab"),
    ).toBeInTheDocument();
    fireEvent.click(links[2]);
    expect(location()).toBe("/dashboard/insights/reports");
  });

  it("shows each project's headline measure, as Topics measured it", () => {
    setTopicsTabOverride(true);
    state.headlines = new Map([
      ["p1", { label: "Resolution rate · 7 days", text: "71%" }],
    ]);
    renderAt("/dashboard/insights/reports");
    expect(state.headlinesAsked).toContain(true);
    const alpha = card("Alpha");
    expect(within(alpha).getByText("1,234")).toBeInTheDocument();
    expect(within(alpha).getByText("71%")).toBeInTheDocument();
    expect(
      within(alpha).getByText("Resolution rate · 7 days"),
    ).toBeInTheDocument();
    // A project Topics measured nothing for keeps its count alone.
    expect(within(card("Beta")).queryByText(/Resolution rate/)).toBeNull();
  });

  // The card says what the project's Topics tab says: this week's units, in
  // its own word, not the 30-day traces.
  it("counts the week Topics read where it is live, and traces elsewhere", () => {
    setTopicsTabOverride(true);
    state.headlines = new Map([
      [
        "p1",
        {
          label: "Resolution rate · 7 days",
          text: "71%",
          total: { count: 184230, label: "Sessions · 7 days" },
        },
      ],
    ]);
    renderAt("/dashboard/insights/ask");
    const alpha = card("Alpha");
    expect(within(alpha).getByText("184,230")).toBeInTheDocument();
    expect(within(alpha).getByText("Sessions · 7 days")).toBeInTheDocument();
    expect(within(alpha).queryByText("Traces · 30 days")).toBeNull();
    expect(
      within(card("Beta")).getByText("Traces · 30 days"),
    ).toBeInTheDocument();
  });

  it.each(["ask", "reports"])(
    "says on the %s page that a share of the sessions is read",
    (tab) => {
      setTopicsTabOverride(true);
      const read = "70% of sessions read";
      const total = { count: 807, label: "Sessions · 7 days", read };
      state.headlines = new Map([
        ["p1", { label: "Resolution rate · 7 days", text: "49%", total }],
      ]);
      renderAt(`/dashboard/insights/${tab}`);
      expect(within(card("Alpha")).getByText(/^70% of/)).toHaveTextContent(
        /^70% of sessions read · /,
      );
      expect(within(card("Beta")).queryByText(/sessions read/)).toBeNull();
    },
  );

  it("holds the numbers' place while the week's read is out", () => {
    setTopicsTabOverride(true);
    state.headlinesLoading = true;
    renderAt("/dashboard/insights/ask");
    const alpha = card("Alpha");
    expect(within(alpha).getAllByTestId("pick-number-loading")).toHaveLength(2);
    expect(within(alpha).queryByText("1,234")).toBeNull();
    expect(within(alpha).queryByText("Traces · 30 days")).toBeNull();
  });

  // The headline is Insights data: it is never read before the licence
  // check, nor for an organization without Insights.
  it.each([
    ["without the Insights licence", { insightsAllowed: false }],
    ["while the licence check loads", { capabilitiesLoading: true }],
  ])("reads no measure %s", (_label, caps) => {
    setTopicsTabOverride(true);
    Object.assign(state, caps);
    state.headlines = new Map([
      ["p1", { label: "Resolution rate · 7 days", text: "71%" }],
    ]);
    renderAt("/dashboard/insights/reports");
    expect(state.headlinesAsked.length).toBeGreaterThan(0);
    expect(state.headlinesAsked.every((asked) => !asked)).toBe(true);
    expect(screen.queryByText("71%")).toBeNull();
  });

  it("reads no measure while the flag is off", () => {
    setTopicsTabOverride(false);
    state.headlines = new Map([
      ["p1", { label: "Resolution rate", text: "71%" }],
    ]);
    renderAt("/dashboard/insights/reports");
    expect(state.headlinesAsked.length).toBeGreaterThan(0);
    expect(state.headlinesAsked.every((asked) => !asked)).toBe(true);
    expect(screen.queryByText("71%")).toBeNull();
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
