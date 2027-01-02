import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  // The project's changes this week: null while loading or unread.
  count: null,
  projects: { data: [], isLoading: false, isError: false },
  // The project's Topics settings read (E01), for "How Topics counts".
  topicsConfig: { data: undefined, isLoading: true, isError: false },
  // The project's prices (E38), for the popover's cost line.
  pricing: { data: undefined, isLoading: true, isError: false },
  // Capability overrides for tests that exercise denied / loading Insights.
  insightsAllowed: { allowed: true, isLoading: false },
  denied: new Set(),
  useLiveReadSpy: vi.fn(),
  useTopicsConfigSpy: vi.fn(),
}));

vi.mock("src/sections/topics/explore/live/liveApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useLiveRead: (...args) => {
    state.useLiveReadSpy(...args);
    return args[0] === "pricing" ? state.pricing : { data: undefined };
  },
}));

// The badge reads the changes summary the Topics pill and the list read.
vi.mock("src/sections/topics/why/whyEntry", async (importOriginal) => ({
  ...(await importOriginal()),
  // New since the last visit is every change unless a test says.
  useChangesSummary: () => ({
    summary:
      state.count === null
        ? null
        : {
            changes: state.count,
            moved: 0,
            fresh: state.fresh ?? state.count,
            seen: state.seen ?? null,
            tooltip: "",
          },
  }),
}));
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: (...args) => {
      state.useTopicsConfigSpy(...args);
      return state.topicsConfig;
    },
  }),
);
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => state.projects,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureAllowed: () => state.insightsAllowed,
  useFeatureDenied: (feature) => state.denied.has(feature),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import { rulesOf } from "src/utils/__tests__/styleRules";
import HubFrame from "../HubFrame";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import { setWhyExplainerOverride } from "src/sections/topics/why/whyExplainerFlag";

const theme = createTheme({ palette: palette("light") });
const ALL_TABS = ["topics", "ask", "reports"];

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

const renderFrame = ({
  url = "/dashboard/insights/p1/topics",
  projectId = "p1",
  projectSource,
  activeTab = "topics",
  tabs = ALL_TABS,
  children = <div>tab page</div>,
} = {}) =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <HubFrame
            projectId={projectId}
            projectSource={projectSource}
            activeTab={activeTab}
            tabs={tabs}
          >
            {children}
          </HubFrame>
          <LocationProbe />
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );

const location = () => screen.getByTestId("location").textContent;
const tabRow = () => screen.getByRole("navigation", { name: "Insights tabs" });

// A live project's Topics settings: three groupings, a map-only lens and a
// lens turned off, which "How Topics counts" leaves out.
const LIVE_CONFIG = {
  project_id: "p1",
  status: "live",
  unit_label: { one: "session", many: "sessions" },
  coverage: { sessions_sorted: 184230, sessions_total: 184230 },
  lenses: [
    { id: "want", name: "What users want", enabled: true, map_only: false },
    { id: "short", name: "Where AI falls short", enabled: true },
    { id: "feel", name: "How users feel", enabled: true, map_only: false },
    { id: "map", name: "Map", enabled: true, map_only: true },
    { id: "refund", name: "Refund reason", enabled: false, map_only: false },
  ],
  topics_per_lens: { want: 14, short: 9, feel: 4, map: 50, refund: 7 },
  readiness_s: 600,
  review_count: 3,
};

beforeEach(() => {
  state.count = null;
  state.fresh = null;
  state.seen = null;
  state.projects = {
    data: [
      { value: "p1", label: "Alpha", kind: "chat" },
      {
        value: "p2",
        label: "Voice concierge",
        source: "simulator",
        kind: "voice",
      },
      { value: "p3", label: "Coder", kind: "agent" },
      { value: "p4", label: "Untold" },
    ],
    isLoading: false,
    isError: false,
  };
  state.topicsConfig = { data: undefined, isLoading: true, isError: false };
  state.pricing = { data: undefined, isLoading: true, isError: false };
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});

afterEach(() => {
  // Unmount first, so no mounted flag listener updates state outside act().
  cleanup();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

it("is as tall as the page's area, which is lower than the window on a phone", () => {
  renderFrame();
  let frame = tabRow();
  while (getComputedStyle(frame).flexDirection !== "column")
    frame = frame.parentElement;
  expect(rulesOf(frame).base).toMatchObject({
    height: "100%",
    "flex-shrink": "0",
  });
});

describe("the Reports tab's change badge", () => {
  const badge = () => screen.queryByRole("link", { name: "Project changes" });

  it("reads N new beside Reports and links to the project's changes", async () => {
    state.count = 7;
    renderFrame();
    expect(
      within(tabRow()).getByRole("link", { name: "Project changes" }),
    ).toBe(badge());
    expect(badge()).toHaveTextContent("7 new");
    expect(badge()).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/reports/why",
    );
    fireEvent.mouseOver(badge());
    expect(
      await screen.findByText("7 changes moved a number in the last 14 days"),
    ).toBeInTheDocument();
  });

  it("says change, not changes, for one", async () => {
    state.count = 1;
    renderFrame();
    expect(badge()).toHaveTextContent("1 new");
    fireEvent.mouseOver(badge());
    expect(
      await screen.findByText("1 change moved a number in the last 14 days"),
    ).toBeInTheDocument();
  });

  it("calls new only the changes since the list was last opened", async () => {
    state.count = 7;
    state.fresh = 2;
    state.seen = "2026-12-15T09:00:00.000Z";
    renderFrame();
    expect(badge()).toHaveTextContent(/^2 new$/);
    fireEvent.mouseOver(badge());
    const words =
      "7 changes moved a number in the last 14 days · 2 new since you last looked";
    expect(await screen.findByText(words)).toBeInTheDocument();
  });

  // The design's badge stays on every screen: with nothing new it says how
  // many changes there are.
  it("stays once every change has been seen, and calls none new", async () => {
    state.count = 7;
    state.fresh = 0;
    state.seen = "2026-12-18T09:00:00.000Z";
    renderFrame();
    expect(badge()).toHaveTextContent(/^7 changes$/);
    fireEvent.mouseOver(badge());
    expect(
      await screen.findByText("7 changes moved a number in the last 14 days"),
    ).toBeInTheDocument();
  });

  it.each([
    ["zero, as when no change detected moved a number", 0],
    ["not known, while loading or when the read fails", null],
  ])("is hidden when the count is %s", (_label, count) => {
    state.count = count;
    renderFrame();
    expect(badge()).toBeNull();
    expect(screen.queryByText("Changes")).toBeNull();
    expect(
      within(tabRow()).getByRole("button", { name: "Insights" }),
    ).toBeInTheDocument();
  });

  it("is hidden with the whyExplainer flag off", () => {
    setWhyExplainerOverride(false);
    state.count = 7;
    renderFrame();
    expect(badge()).toBeNull();
  });
});

describe("the hub's project picker", () => {
  const openPicker = () =>
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Project" }));

  it("groups All projects under Scope, then the projects, each with its kind where known", () => {
    renderFrame();
    openPicker();
    const listbox = screen.getByRole("listbox");
    const scope = within(listbox).getByText("Scope");
    const projects = within(listbox).getByText("Projects");
    expect(
      scope.compareDocumentPosition(projects) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Each option is named by the project alone; its kind is a hint beside it.
    const all = screen.getByRole("option", { name: "All projects" });
    expect(all).toHaveTextContent("Topics only");
    expect(
      all.compareDocumentPosition(projects) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // The kind comes from the server: Chat, Agent or Voice.
    for (const [name, kind] of [
      ["Alpha", "Chat"],
      ["Voice concierge", "Voice"],
      ["Coder", "Agent"],
    ]) {
      const option = screen.getByRole("option", { name });
      expect(within(option).getByText(kind)).toHaveAttribute(
        "aria-hidden",
        "true",
      );
      expect(
        projects.compareDocumentPosition(option) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    }
    // No kind, no hint.
    expect(screen.getByRole("option", { name: "Untold" }).textContent).toBe(
      "Untold",
    );
  });

  it("falls back to Voice for a simulator project the list gives no kind", () => {
    state.projects.data[1] = {
      value: "p2",
      label: "Voice concierge",
      source: "simulator",
    };
    renderFrame();
    openPicker();
    const voice = screen.getByRole("option", { name: "Voice concierge" });
    expect(voice.textContent).toBe("Voice conciergeVoice");
  });

  it("opens the tab's pick page for All projects", () => {
    renderFrame();
    openPicker();
    fireEvent.click(screen.getByRole("option", { name: "All projects" }));
    expect(location()).toBe("/dashboard/insights/topics");
    expect(enqueueSnackbar).toHaveBeenLastCalledWith(
      "Showing all projects together. Click a project to open its topics.",
      { variant: "info" },
    );
  });

  // The design stays on the tab: Ask and Reports ask for a project there.
  it.each([
    ["Ask", "ask"],
    ["Insights", "reports"],
  ])("keeps %s for All projects, on its pick page", (_label, tab) => {
    renderFrame({ url: `/dashboard/insights/p1/${tab}`, activeTab: tab });
    openPicker();
    fireEvent.click(screen.getByRole("option", { name: "All projects" }));
    expect(location()).toBe(`/dashboard/insights/${tab}`);
    expect(enqueueSnackbar).toHaveBeenLastCalledWith(
      "All projects works on the Topics tab. Pick a project here, or switch to Topics.",
      { variant: "info" },
    );
  });

  it("puts the project's name back when Escape closes a narrowed list", () => {
    renderFrame();
    const input = screen.getByRole("combobox", { name: "Project" });
    fireEvent.change(input, { target: { value: "zzzz" } });
    expect(screen.getByText("No matching project")).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(input).toHaveValue("Alpha");
    openPicker();
    expect(screen.getByRole("option", { name: "Coder" })).toBeInTheDocument();
  });

  it("keeps one flat list of projects with the topicsTab flag off", () => {
    setTopicsTabOverride(false);
    renderFrame({
      url: "/dashboard/insights/p1/ask",
      activeTab: "ask",
      tabs: ["ask", "reports"],
    });
    openPicker();
    const listbox = screen.getByRole("listbox");
    expect(within(listbox).queryByText("Scope")).toBeNull();
    expect(within(listbox).queryByText("Projects")).toBeNull();
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Alpha", "Voice concierge", "Coder", "Untold"]);
  });
});

describe("the How they fit together popover", () => {
  const NAME = "How they fit together";
  const HOW = /^How Topics counts/;
  const openFit = () => {
    fireEvent.click(screen.getByRole("button", { name: NAME }));
    return screen.getByRole("dialog", { name: NAME });
  };

  it("starts each tab's link at its left and closes from its Close button", async () => {
    renderFrame();
    const dialog = openFit();
    const links = within(dialog).getAllByRole("link");
    expect(links).toHaveLength(3);
    links.forEach((link) =>
      expect(window.getComputedStyle(link).justifyContent).toBe("flex-start"),
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(location()).toBe("/dashboard/insights/p1/topics");
  });

  it("lists three hand-offs, the last from Ask and Insights to Topics", () => {
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    const dialog = openFit();
    const handOffs = within(
      within(dialog).getByRole("list", { name: "Hand-offs" }),
    ).getAllByRole("listitem");
    expect(handOffs).toHaveLength(3);
    expect(handOffs[0]).toHaveTextContent(
      "Topics to Ask: check one thing in every session of this topic",
    );
    expect(handOffs[1]).toHaveTextContent(
      "Topics to Insights: explain this topic",
    );
    expect(handOffs[2]).toHaveTextContent(
      "Ask / Insights to Topics: track as a topic",
    );
    // One short line under each column, as the design words it.
    expect(
      within(dialog).getByText("Groups every session, always on"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("Your yes/no question, every session"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("A deep report on a sample"),
    ).toBeInTheDocument();
  });

  it("words the columns and hand-offs in an agent's runs and a voice project's calls", () => {
    renderFrame({
      url: "/dashboard/insights/p3/ask",
      projectId: "p3",
      activeTab: "ask",
    });
    let dialog = openFit();
    expect(
      within(dialog).getByText("Your yes/no question, every run"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText("check one thing in every run of this topic"),
    ).toBeInTheDocument();
    cleanup();
    renderFrame({
      url: "/dashboard/insights/p2/ask",
      projectId: "p2",
      activeTab: "ask",
    });
    dialog = openFit();
    expect(
      within(dialog).getByText("Groups every call, always on"),
    ).toBeInTheDocument();
  });

  it("says on hover that each column opens its tab", async () => {
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    const dialog = openFit();
    fireEvent.mouseOver(
      within(dialog).getByRole("link", {
        name: "Insights, Why is it happening?",
      }),
    );
    expect(
      await screen.findByText("Open the Insights tab"),
    ).toBeInTheDocument();
  });

  it("says what the ⓘ opens on hover", async () => {
    renderFrame();
    fireEvent.mouseOver(screen.getByRole("button", { name: NAME }));
    expect(
      await screen.findByText(
        "How the Topics, Ask and Insights tabs fit together",
      ),
    ).toBeInTheDocument();
  });

  it("leaves out the hand-off to Topics while the project has no Topics tab", () => {
    renderFrame({
      url: "/dashboard/insights/p1/ask",
      activeTab: "ask",
      tabs: ["ask", "reports"],
    });
    const dialog = openFit();
    expect(
      within(dialog).queryByRole("list", { name: "Hand-offs" }),
    ).toBeNull();
  });

  it("says how Topics counts on a project's Topics tab, in a wider popover", () => {
    state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
    renderFrame();
    const dialog = openFit();
    expect(
      within(dialog).getByRole("heading", { name: "How Topics counts Alpha" }),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("184,230")).toBeInTheDocument();
    expect(within(dialog).getByText("552,690")).toBeInTheDocument();
    expect(within(dialog).getByText("27")).toBeInTheDocument();
    expect(within(dialog).getByText("~10 min")).toBeInTheDocument();
    expect(window.getComputedStyle(dialog).width).toBe("640px");
  });

  it.each([
    ["Ask", "/dashboard/insights/p1/ask", "ask", "p1"],
    ["Insights", "/dashboard/insights/p1/reports", "reports", "p1"],
    ["the pick page", "/dashboard/insights/topics", "topics", null],
  ])("keeps the narrow popover on %s", (_label, url, tab, id) => {
    state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
    renderFrame({ url, activeTab: tab, projectId: id });
    const dialog = openFit();
    expect(within(dialog).queryByRole("heading", { name: HOW })).toBeNull();
    expect(window.getComputedStyle(dialog).width).toBe("420px");
  });

  // The prices a billed project reads (E38): per 1,000 units.
  const BILLED = {
    billed: true,
    per_1k: {
      topics: { fast: 1.5, balanced: 2.2, thorough: 3 },
      ask: 59,
      reports: 1000,
    },
  };

  it("says what each tab costs for 1,000 of the project's units", () => {
    state.pricing = { data: BILLED, isLoading: false };
    state.topicsConfig = {
      data: { ...LIVE_CONFIG, reading_model: "balanced" },
      isLoading: false,
    };
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    const dialog = openFit();
    expect(
      within(dialog).getByText(
        "Est. cost per 1,000 sessions: Topics ~$0.02 · Ask ~$0.59 · Insights ~$10.00",
      ),
    ).toBeInTheDocument();
  });

  it("names the project's unit and leaves out a tab it does not have", () => {
    state.pricing = { data: BILLED, isLoading: false };
    state.topicsConfig = {
      data: { unit_label: { one: "call", many: "calls" } },
      isLoading: false,
    };
    renderFrame({
      url: "/dashboard/insights/p1/ask",
      activeTab: "ask",
      tabs: ["ask", "reports"],
    });
    expect(
      within(openFit()).getByText(
        "Est. cost per 1,000 calls: Ask ~$0.59 · Insights ~$10.00",
      ),
    ).toBeInTheDocument();
  });

  it.each([
    ["nothing is billed", { billed: false, per_1k: BILLED.per_1k }],
    ["the prices are unread", undefined],
  ])("has no cost line while %s", (_label, data) => {
    state.pricing = { data, isLoading: false };
    state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    expect(within(openFit()).queryByText(/^Credits per/)).toBeNull();
  });

  it("opens the Topics settings from Open Settings and closes", async () => {
    state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
    renderFrame({ url: "/dashboard/insights/p1/topics?lens=short" });
    const dialog = openFit();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Open Settings" }),
    );
    // The tab keeps its lens.
    expect(location()).toBe(
      "/dashboard/insights/p1/topics?lens=short&settings=1",
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});

// The frame stays mounted while the pages below it change.
describe("the frame's scroll", () => {
  function Pages() {
    const navigate = useNavigate();
    return (
      <>
        <div>tab page</div>
        <button
          type="button"
          onClick={() => navigate("/dashboard/insights/p1/topics?days=30")}
        >
          Change period
        </button>
        <button
          type="button"
          onClick={() => navigate("/dashboard/insights/p1/topics/want/t1")}
        >
          Open topic
        </button>
      </>
    );
  }

  it("keeps the place on a query change and opens a new page at its top", () => {
    renderFrame({ children: <Pages /> });
    const scroller = screen.getByText("tab page").parentElement;
    scroller.scrollTop = 480;

    fireEvent.click(screen.getByRole("button", { name: "Change period" }));
    expect(location()).toBe("/dashboard/insights/p1/topics?days=30");
    expect(scroller.scrollTop).toBe(480);

    fireEvent.click(screen.getByRole("button", { name: "Open topic" }));
    expect(location()).toBe("/dashboard/insights/p1/topics/want/t1");
    expect(screen.getByText("tab page").parentElement).toBe(scroller);
    expect(scroller.scrollTop).toBe(0);
  });
});

// Ask and Reports ignore Topics' filters, and Topics keeps them for itself.
describe("the Topics tab's own view", () => {
  const VIEW = "lens=short&days=30&cohort=c1";

  it("comes back with its lens, period and filters after a trip to Ask", () => {
    renderFrame({ url: `/dashboard/insights/p1/topics?${VIEW}` });
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    expect(location()).toBe("/dashboard/insights/p1/ask");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Insights" }));
    expect(location()).toBe("/dashboard/insights/p1/reports");
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Topics" }));
    expect(location()).toBe(`/dashboard/insights/p1/topics?${VIEW}`);
  });

  it("comes back on T too, without a one-off preview", () => {
    renderFrame({ url: `/dashboard/insights/p1/topics?${VIEW}&state=empty` });
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Ask" }));
    fireEvent.keyDown(document.body, { key: "t" });
    expect(location()).toBe(`/dashboard/insights/p1/topics?${VIEW}`);
  });

  it("opens plain Topics when it was never shown", () => {
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    fireEvent.click(within(tabRow()).getByRole("button", { name: "Topics" }));
    expect(location()).toBe("/dashboard/insights/p1/topics");
  });
});

// On a wide screen the header keeps inert date and filter controls where a
// tab owns its scope, so the header does not jump between tabs.
describe("the header's inert scope controls", () => {
  beforeEach(() => {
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
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each([
    ["Ask", "/dashboard/insights/p1/ask", "ask"],
    ["a report", "/dashboard/insights/p1/reports", "reports"],
    ["an explanation", "/dashboard/insights/p1/reports/why/e1", "topics"],
  ])(
    "names no date range on %s, whose own scope is the one that counts",
    (_label, url, activeTab) => {
      renderFrame({ url, activeTab });
      const date = screen.getByText("Date range").closest("button");
      expect(date).toBeDisabled();
      expect(screen.getByText("Filter").closest("button")).toBeDisabled();
      expect(screen.queryByText("Past 7D")).toBeNull();
    },
  );

  // Topics' own controls take this place once its view mounts; until then
  // (and with no project picked) the placeholder keeps Topics' range.
  it.each([
    ["Topics", "/dashboard/insights/p1/topics", "p1"],
    ["the pick page", "/dashboard/insights/ask", null],
  ])("keeps Topics' range on %s", (_label, url, projectId) => {
    renderFrame({ url, projectId, activeTab: projectId ? "topics" : "ask" });
    expect(screen.getByText("Past 7D").closest("button")).toBeDisabled();
    expect(screen.queryByText("Date range")).toBeNull();
  });

  // The changes list reads the last two weeks; an explanation reads the
  // change it explains.
  it.each([
    [
      "the changes list",
      "/dashboard/insights/p1/reports/why",
      "The last 14 days",
    ],
    [
      "an explanation",
      "/dashboard/insights/p1/reports/why/e1",
      "Set by the change being explained",
    ],
    ["Ask", "/dashboard/insights/p1/ask", "Set in the question’s scope"],
  ])("says why they rest on %s", async (_label, url, tip) => {
    renderFrame({ url, activeTab: url.includes("/ask") ? "ask" : "reports" });
    fireEvent.mouseOver(
      screen.getByText("Date range").closest("button").parentElement,
    );
    expect(await screen.findByText(tip)).toBeInTheDocument();
  });
});

// The Observe tab bar's keys work in the hub too.
describe("the hub's keyboard shortcuts", () => {
  const press = (key, init = {}, target = document.body) =>
    fireEvent.keyDown(target, { key, ...init });

  it("opens Reports on A and Topics on T", () => {
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    press("a");
    expect(location()).toBe("/dashboard/insights/p1/reports");
    press("T");
    expect(location()).toBe("/dashboard/insights/p1/topics");
  });

  it.each([
    ["1", "/dashboard/observe/p1/llm-tracing?tab=traces&selectedTab=trace"],
    ["2", "/dashboard/observe/p1/sessions?tab=sessions"],
    ["3", "/dashboard/observe/p1/users?tab=users"],
  ])("opens the project's view on %s", (key, to) => {
    renderFrame({
      url: "/dashboard/insights/p1/reports",
      activeTab: "reports",
      projectSource: "observe",
    });
    press(key);
    expect(location()).toBe(to);
  });

  // Until the project is read it may be a voice project, which has no
  // Sessions or Users.
  it("waits for the project before opening Sessions or Users", () => {
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    press("2");
    press("3");
    expect(location()).toBe("/dashboard/insights/p1/ask");
    press("1");
    expect(location()).toBe(
      "/dashboard/observe/p1/llm-tracing?tab=traces&selectedTab=trace",
    );
  });

  it("has no Sessions or Users to open on a voice project", () => {
    renderFrame({
      url: "/dashboard/insights/p1/ask",
      activeTab: "ask",
      projectSource: "simulator",
    });
    press("2");
    press("3");
    expect(location()).toBe("/dashboard/insights/p1/ask");
    press("1");
    expect(location()).toBe(
      "/dashboard/observe/p1/llm-tracing?tab=traces&selectedTab=trace",
    );
  });

  it("keeps the open tab's report", () => {
    renderFrame({
      url: "/dashboard/insights/p1/reports?report=r1",
      activeTab: "reports",
    });
    press("a");
    expect(location()).toBe("/dashboard/insights/p1/reports?report=r1");
  });

  it("leaves a key typed into a field, with a modifier or held down", () => {
    renderFrame({
      url: "/dashboard/insights/p1/ask",
      activeTab: "ask",
      children: <input aria-label="Question" />,
    });
    const field = screen.getByRole("textbox", { name: "Question" });
    field.focus();
    press("a", {}, field);
    field.blur();
    press("a", { metaKey: true });
    press("a", { repeat: true });
    press("t", { ctrlKey: true });
    expect(location()).toBe("/dashboard/insights/p1/ask");
  });

  it("opens the pick pages with no project picked, and no view", () => {
    renderFrame({
      url: "/dashboard/insights/ask",
      projectId: null,
      activeTab: "ask",
    });
    press("1");
    expect(location()).toBe("/dashboard/insights/ask");
    press("a");
    expect(location()).toBe("/dashboard/insights/reports");
  });
});

describe("How they fit together capability gating", () => {
  afterEach(() => {
    state.insightsAllowed = { allowed: true, isLoading: false };
    state.denied = new Set();
    state.useLiveReadSpy.mockReset();
    state.useTopicsConfigSpy.mockReset();
  });

  it("skips pricing and Topics config reads when Insights is denied", () => {
    state.insightsAllowed = { allowed: false, isLoading: false };
    state.denied = new Set(["insights"]);
    state.topicsConfig = {
      data: LIVE_CONFIG,
      isLoading: false,
      isError: false,
    };
    state.pricing = {
      data: {
        billed: true,
        per_1k: { topics: { fast: 1.5 }, ask: 59, reports: 1000 },
      },
      isLoading: false,
      isError: false,
    };
    state.useLiveReadSpy.mockReset();
    state.useTopicsConfigSpy.mockReset();
    renderFrame({ activeTab: "topics" });
    fireEvent.click(
      screen.getByRole("button", { name: "How they fit together" }),
    );
    const dialog = screen.getByRole("dialog", {
      name: "How they fit together",
    });
    expect(dialog).toBeInTheDocument();
    expect(state.useLiveReadSpy).not.toHaveBeenCalled();
    expect(state.useTopicsConfigSpy).not.toHaveBeenCalled();
    expect(within(dialog).queryByText(/Est\. cost per 1,000/)).toBeNull();
    expect(
      within(dialog).queryByRole("heading", { name: /^How Topics counts/ }),
    ).toBeNull();
  });

  it("skips pricing and Topics config reads while Insights capability is loading", () => {
    state.insightsAllowed = { allowed: false, isLoading: true };
    state.useLiveReadSpy.mockReset();
    state.useTopicsConfigSpy.mockReset();
    renderFrame({ activeTab: "topics" });
    fireEvent.click(
      screen.getByRole("button", { name: "How they fit together" }),
    );
    expect(state.useLiveReadSpy).not.toHaveBeenCalled();
    expect(state.useTopicsConfigSpy).not.toHaveBeenCalled();
  });

  it("passes upgradeRefusalHandled on HubFitCost and HubTopicsHow reads when allowed", () => {
    state.topicsConfig = {
      data: LIVE_CONFIG,
      isLoading: false,
      isError: false,
    };
    state.useLiveReadSpy.mockReset();
    state.useTopicsConfigSpy.mockReset();
    renderFrame({ activeTab: "topics" });
    fireEvent.click(
      screen.getByRole("button", { name: "How they fit together" }),
    );
    expect(state.useLiveReadSpy).toHaveBeenCalledWith(
      "pricing",
      { project_id: "p1" },
      true,
      { upgradeRefusalHandled: true },
    );
    expect(state.useTopicsConfigSpy).toHaveBeenCalledWith("p1", {
      upgradeRefusalHandled: true,
    });
  });
});
