import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const state = vi.hoisted(() => ({
  config: { data: undefined, isLoading: true, isError: false },
  projects: { data: [], isLoading: false, isError: false },
  canWrite: true,
}));

vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: () => state.config,
  }),
);
vi.mock("src/api/errorFeed/error-feed", () => ({
  useObserveProjectList: () => state.projects,
}));
vi.mock("src/sections/projects/runPermission", () => ({
  useCanStartRuns: () => state.canWrite,
}));

import HubTopicsHow from "../HubTopicsHow";

const theme = createTheme({ palette: palette("light") });

// A live project's settings: three groupings, plus a map-only lens and a
// lens turned off.
const LIVE = {
  project_id: "p1",
  status: "live",
  unit_label: { one: "session", many: "sessions" },
  coverage: { sessions_sorted: 184230, sessions_total: 184230 },
  lenses: [
    { id: "want", name: "What users want", enabled: true, map_only: false },
    { id: "short", name: "Where AI falls short", enabled: true },
    { id: "feel", name: "How users feel" },
    { id: "map", name: "Map", enabled: true, map_only: true },
    { id: "refund", name: "Refund reason", enabled: false },
  ],
  topics_per_lens: { want: 14, short: 9, feel: 4, map: 50, refund: 7 },
  readiness_s: 600,
  review_count: 3,
};

function LocationProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="location">{`${pathname}${search}`}</output>;
}

const onClose = vi.fn();
const TOPICS_TAB = "/dashboard/insights/p1/topics?lens=want&days=14";
const renderHow = (projectId = "p1", url = TOPICS_TAB) =>
  render(
    <ThemeProvider theme={theme}>
      <MemoryRouter initialEntries={[url]}>
        <HubTopicsHow projectId={projectId} onClose={onClose} />
        <LocationProbe />
      </MemoryRouter>
    </ThemeProvider>,
  );
const live = (patch = {}) => {
  state.config = {
    data: { ...LIVE, ...patch },
    isLoading: false,
    isError: false,
  };
};
const section = () =>
  screen.getByRole("region", { name: /^How Topics counts/ });
const location = () => screen.getByTestId("location").textContent;

beforeEach(() => {
  state.config = { data: undefined, isLoading: true, isError: false };
  state.projects = {
    data: [
      { value: "p1", label: "support-agent", kind: "chat" },
      { value: "p2", label: "coding-agent", kind: "agent" },
    ],
    isLoading: false,
    isError: false,
  };
  state.canWrite = true;
  onClose.mockClear();
});

describe("How Topics counts", () => {
  it("names the project and shows its four numbers", () => {
    live();
    renderHow();
    const how = section();
    expect(
      within(how).getByRole("heading", {
        name: "How Topics counts support-agent",
      }),
    ).toBeInTheDocument();
    const steps = within(
      within(how).getByRole("list", { name: "What Topics counted" }),
    ).getAllByRole("listitem");
    expect(steps.map((step) => step.textContent)).toEqual([
      "184,230sessions read this week",
      "552,690one-line summaries: one per session for each of the 3 groupings",
      "2714 in What users want, 9 in Where AI falls short, 4 in How users feel",
      "~10 minuntil a new session is sorted",
    ]);
    expect(
      within(how).getByText(/^Once a night it looks for new groups\./),
    ).toBeInTheDocument();
    expect(
      within(how).getByText(
        "3 groupings on · 3 new topics waiting in Review new topics",
      ),
    ).toBeInTheDocument();
  });

  it("says which new topics wait for a review", () => {
    live({ reading_mode: "model" });
    const { unmount } = renderHow();
    expect(
      within(section()).getByText(
        /It adds topics while many sessions are in none; a single group that grows waits for your review\./,
      ),
    ).toBeInTheDocument();
    unmount();
    // Without a model it only proposes them.
    live({ reading_mode: "basic" });
    renderHow();
    expect(
      within(section()).getByText(/New topics wait for your review, and/),
    ).toBeInTheDocument();
  });

  it("leaves map-only and turned-off lenses out of the groupings", () => {
    live();
    renderHow();
    const how = section();
    expect(within(how).queryByText(/Map/)).toBeNull();
    expect(within(how).queryByText(/Refund reason/)).toBeNull();
    // 14 + 9 + 4, not the 50 map topics or the 7 of the lens turned off.
    expect(within(how).getByText("27")).toBeInTheDocument();
  });

  it.each([
    [60, "~1 min"],
    [90, "~2 min"],
    [600, "~10 min"],
    [3600, "~1 h"],
    [7200, "~2 h"],
  ])("reads a quiet time of %s seconds as %s", (seconds, text) => {
    live({ readiness_s: seconds });
    renderHow();
    expect(within(section()).getByText(text)).toBeInTheDocument();
  });

  it("uses the project's unit words", () => {
    live({ unit_label: { one: "call", many: "calls" } });
    renderHow();
    const how = section();
    expect(within(how).getByText("calls read this week")).toBeInTheDocument();
    expect(
      within(how).getByText("until a new call is sorted"),
    ).toBeInTheDocument();
  });

  it("speaks of one grouping and one new topic in the singular", () => {
    live({
      lenses: [{ id: "want", name: "What users want", enabled: true }],
      review_count: 1,
    });
    renderHow();
    const how = section();
    expect(
      within(how).getByText(
        "one-line summaries: one per session for its 1 grouping",
      ),
    ).toBeInTheDocument();
    expect(
      within(how).getByText(
        "1 grouping on · 1 new topic waiting in Review new topics",
      ),
    ).toBeInTheDocument();
  });

  it("shows a dash, not zero, while the sessions read are not known", () => {
    live({ coverage: { sessions_sorted: null, sessions_total: null } });
    renderHow();
    expect(within(section()).getAllByText("—")).toHaveLength(2);
  });

  it("says this project when the list does not hold it", () => {
    live();
    renderHow("p9");
    expect(
      screen.getByRole("heading", { name: "How Topics counts this project" }),
    ).toBeInTheDocument();
  });

  it.each([
    ["loading", { data: undefined, isLoading: true, isError: false }],
    ["failed", { data: undefined, isLoading: false, isError: true }],
    ["off", { data: { ...LIVE, status: "off" }, isLoading: false }],
    [
      "a preview",
      { data: { ...LIVE, status: "previewing" }, isLoading: false },
    ],
  ])("shows nothing while the settings read is %s", (_label, read) => {
    state.config = read;
    renderHow();
    expect(screen.queryByRole("region")).toBeNull();
    expect(screen.queryByText(/How Topics counts/)).toBeNull();
  });

  it.each(["backfilling", "paused_credits"])(
    "shows while Topics is %s",
    (status) => {
      live({ status });
      renderHow();
      expect(section()).toBeInTheDocument();
    },
  );

  it("opens the Topics settings from Open Settings, keeping the tab's view", () => {
    live();
    renderHow();
    fireEvent.click(
      within(section()).getByRole("button", { name: "Open Settings" }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(location()).toBe(
      "/dashboard/insights/p1/topics?lens=want&days=14&settings=1",
    );
  });

  it("opens the Topics tab with its settings from a topic page", () => {
    live();
    renderHow("p1", "/dashboard/insights/p1/topics/want/t1?days=7");
    fireEvent.click(
      within(section()).getByRole("button", { name: "Open Settings" }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(location()).toBe("/dashboard/insights/p1/topics?settings=1");
  });

  it("offers no Open Settings to a viewer", () => {
    state.canWrite = false;
    live();
    renderHow();
    expect(
      within(section()).queryByRole("button", { name: "Open Settings" }),
    ).toBeNull();
    // The numbers still show.
    expect(within(section()).getByText("184,230")).toBeInTheDocument();
  });
});
