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
}));

vi.mock("src/sections/topics/why/useChangeCount", async (importOriginal) => ({
  ...(await importOriginal()),
  useChangeCount: () => ({ count: state.count, isLoading: false }),
}));
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => state.projects,
}));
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

beforeEach(() => {
  state.count = null;
  state.projects = {
    data: [
      { value: "p1", label: "Alpha" },
      { value: "p2", label: "Voice concierge", source: "simulator" },
    ],
    isLoading: false,
    isError: false,
  };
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
    expect(screen.getByRole("option", { name: "Alpha" }).textContent).toBe(
      "Alpha",
    );
    const voice = screen.getByRole("option", { name: "Voice concierge" });
    expect(within(voice).getByText("Voice")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(
      projects.compareDocumentPosition(voice) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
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
    ).toEqual(["Alpha", "Voice concierge"]);
  });
});

describe("the How they fit together popover", () => {
  const NAME = "How they fit together";

  it("starts each tab's link at its left and closes from its Close button", async () => {
    renderFrame();
    fireEvent.click(screen.getByRole("button", { name: NAME }));
    const dialog = screen.getByRole("dialog", { name: NAME });
    const links = within(dialog).getAllByRole("link");
    expect(links).toHaveLength(3);
    links.forEach((link) =>
      expect(window.getComputedStyle(link).justifyContent).toBe("flex-start"),
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(location()).toBe("/dashboard/insights/p1/topics");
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
