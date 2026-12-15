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
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  // The project's changes this week: null while loading or unread.
  count: null,
  projects: { data: [], isLoading: false, isError: false },
  // The project's Topics settings read (E01), for "How Topics counts".
  topicsConfig: { data: undefined, isLoading: true, isError: false },
  // Whether the deployment allows the assistant, so its floating button shows.
  assistant: true,
}));

vi.mock("src/sections/topics/why/useChangeCount", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangeCount: () => ({ count: state.count, isLoading: false }),
}));
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: () => state.topicsConfig,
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
  useFeatureAllowed: () => ({ allowed: state.assistant }),
  useFeatureDenied: () => false,
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));

import HubFrame from "../HubFrame";
import { FALCON_FAB_CLEARANCE } from "src/sections/falcon-ai/components/FalconAIFab";
import { rulesOf } from "src/utils/__tests__/styleRules";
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
  activeTab = "topics",
  tabs = ALL_TABS,
  children = <div>tab page</div>,
} = {}) =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <HubFrame projectId={projectId} activeTab={activeTab} tabs={tabs}>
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
  state.assistant = true;
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
});

afterEach(() => {
  // Unmount first, so no mounted flag listener updates state outside act().
  cleanup();
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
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
    expect(await screen.findByText("7 changes this week")).toBeInTheDocument();
  });

  it("says change, not changes, for one", async () => {
    state.count = 1;
    renderFrame();
    expect(badge()).toHaveTextContent("1 new");
    fireEvent.mouseOver(badge());
    expect(await screen.findByText("1 change this week")).toBeInTheDocument();
  });

  it.each([
    ["zero", 0],
    ["not known, while loading or when the read fails", null],
  ])("is hidden when the count is %s", (_label, count) => {
    state.count = count;
    renderFrame();
    expect(badge()).toBeNull();
    expect(screen.queryByText("Changes")).toBeNull();
    expect(
      within(tabRow()).getByRole("button", { name: "Reports" }),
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

  it("lists three hand-offs, the last from Ask and Reports to Topics", () => {
    renderFrame({ url: "/dashboard/insights/p1/ask", activeTab: "ask" });
    const dialog = openFit();
    const handOffs = within(
      within(dialog).getByRole("list", { name: "Hand-offs" }),
    ).getAllByRole("listitem");
    expect(handOffs).toHaveLength(3);
    expect(handOffs[0]).toHaveTextContent("Topics to Ask: Check one thing");
    expect(handOffs[1]).toHaveTextContent("Topics to Reports: Explain a topic");
    expect(handOffs[2]).toHaveTextContent(
      "Ask / Reports to Topics: Track as a topic",
    );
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
    ["Reports", "/dashboard/insights/p1/reports", "reports", "p1"],
    ["the pick page", "/dashboard/insights/topics", "topics", null],
  ])("keeps the narrow popover on %s", (_label, url, tab, id) => {
    state.topicsConfig = { data: LIVE_CONFIG, isLoading: false };
    renderFrame({ url, activeTab: tab, projectId: id });
    const dialog = openFit();
    expect(within(dialog).queryByRole("heading", { name: HOW })).toBeNull();
    expect(window.getComputedStyle(dialog).width).toBe("420px");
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

// The floating assistant button (FalconAIFab: fixed, 84px above the bottom,
// 40px tall) shows from sm up, over the bottom right of the tab.
describe("room for the floating assistant button", () => {
  const SM_UP = "@media(min-width:600px)";
  const scrollerRules = () =>
    rulesOf(screen.getByText("tab page").parentElement);

  it("ends the tab 8px above the button from sm up", () => {
    expect(FALCON_FAB_CLEARANCE).toBe(84 + 40 + 8);
    renderFrame();
    const rules = scrollerRules();
    expect(rules[SM_UP]["padding-bottom"]).toBe(`${FALCON_FAB_CLEARANCE}px`);
    // A phone has the tab row's assistant button instead, so no room.
    expect(parseFloat(rules.base["padding-bottom"])).toBe(0);
  });

  it("leaves no room where the assistant is not allowed", () => {
    state.assistant = false;
    renderFrame();
    const rules = scrollerRules();
    expect(parseFloat(rules.base["padding-bottom"])).toBe(0);
    expect(rules[SM_UP]?.["padding-bottom"]).toBeUndefined();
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
});
