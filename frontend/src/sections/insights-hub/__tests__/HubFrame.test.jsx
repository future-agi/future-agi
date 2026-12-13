import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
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
} = {}) =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[url]}>
          <HubFrame projectId={projectId} activeTab={activeTab} tabs={tabs}>
            <div>tab page</div>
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
      all.compareDocumentPosition(projects) &
        Node.DOCUMENT_POSITION_FOLLOWING,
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
