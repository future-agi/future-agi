import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const h = vi.hoisted(() => ({ org: vi.fn(), live: vi.fn() }));
vi.mock("src/sections/topics/explore/live/customize/customizeApi", () => ({
  useOrgOverview: (...args) => h.org(...args),
}));
vi.mock("src/sections/topics/explore/live/liveApi", () => ({
  useLiveRead: (...args) => h.live(...args),
}));

import TopicsWidget from "../TopicsWidget";

// A Topics view on a dashboard draws with the Topics read itself.

const theme = createTheme({ palette: palette("light") });

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>;
}

function show(queryConfig) {
  render(
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <TopicsWidget widget={{ id: "w1", query_config: queryConfig }} />
        <Where />
      </ThemeProvider>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  h.live.mockReturnValue({ data: undefined, isLoading: false });
});

describe("a Topics widget", () => {
  it("draws All projects from its read, with the filters it was added with", () => {
    h.org.mockReturnValue({
      isLoading: false,
      data: {
        projects: [
          {
            project_id: "p1",
            name: "support-agent",
            sessions: 183123,
            previous_sessions: 171557,
            measure: { value: 0.71, delta: -0.05 },
            worth_a_look: { text: "Refund status dropped after v2.4" },
          },
        ],
      },
    });
    const filters = [{ column_id: "model" }];
    show({ source: "topics", view: "org_overview", params: { filters } });

    expect(h.org.mock.calls[0][3]).toEqual(filters);
    expect(screen.getByText("support-agent")).toBeInTheDocument();
    expect(screen.getByText("+7% vs last week")).toBeInTheDocument();
    expect(screen.getByText("71%")).toBeInTheDocument();
    expect(screen.getByText("▼ 5 pts")).toBeInTheDocument();
    expect(
      screen.getByText("Refund status dropped after v2.4"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByText("support-agent"));
    expect(screen.getByTestId("where").textContent).toBe(
      "/dashboard/insights/p1/topics",
    );
  });

  it("says so when no project has Topics on", () => {
    h.org.mockReturnValue({ isLoading: false, data: { projects: [] } });
    show({ source: "topics", view: "org_overview", params: {} });
    expect(screen.getByText("No projects with Topics on")).toBeInTheDocument();
  });

  it("draws a project's Explore view as its answer", () => {
    h.live.mockReturnValue({
      isLoading: false,
      data: { answer: { text: "Refund status fell 31 points" } },
    });
    show({
      source: "topics",
      view: "explore:moved",
      project_id: "p1",
      params: {},
    });
    const [kind, params, enabled] = h.live.mock.calls[0];
    expect(kind).toBe("explore");
    expect(params).toMatchObject({ project_id: "p1", view: "moved" });
    expect(enabled).toBe(true);
    expect(
      screen.getByText("Refund status fell 31 points"),
    ).toBeInTheDocument();
  });

  // The Explore card's map, added to a dashboard, answers as the card does.
  it("draws the conversation map as its answer, read in a few dots", () => {
    const group = (id, size, x, extra = {}) => ({
      id,
      kind: "topic",
      size,
      centroid: [x, 0, 0],
      lobes: [],
      flags: {},
      ...extra,
    });
    h.live.mockReturnValue({
      isLoading: false,
      data: {
        meta: { answer: { text: "Refund status · 31% unresolved" } },
        clusters: [
          group("refund", 1200, 0, { lobes: [{ id: "refund:fail" }] }),
          group("track", 4400, 2),
          group("sug:1", 100, 1, { kind: "emerging" }),
        ],
      },
    });
    show({
      source: "topics",
      view: "map",
      project_id: "p1",
      params: { lens: "short" },
    });
    const call = h.live.mock.calls.find(([kind]) => kind === "map");
    expect(call[1]).toMatchObject({
      project_id: "p1",
      lens: "short",
      max_points: 100,
    });
    expect(call[2]).toBe(true);
    expect(
      screen.getByText("Refund status · 31% unresolved"),
    ).toBeInTheDocument();
    // The map drawn small, as Explore's Map tile: a disc per group.
    const preview = screen.getByTestId("tile-map-preview");
    expect(preview.querySelectorAll("circle")).toHaveLength(3);
  });

  // QA: the widget's map was a 48 px strip of group discs in a tall card,
  // not a small map drawn from the 100-dot read.
  it("draws the read's dots as a small map, the failing part's red", () => {
    const dot = (id, x, y, lobe = null) => ({
      id,
      x,
      y,
      cluster_id: "refund",
      lobe_id: lobe,
    });
    h.live.mockReturnValue({
      isLoading: false,
      data: {
        meta: { answer: { text: "Refund status · 31% unresolved" } },
        clusters: [
          {
            id: "refund",
            kind: "topic",
            size: 1200,
            centroid: [0, 0, 0],
            lobes: [{ id: "refund:fail" }],
            flags: {},
          },
        ],
        points: [dot("a", 0, 0, "refund:fail"), dot("b", 1, 2), dot("c", 3, 1)],
      },
    });
    show({ source: "topics", view: "map", project_id: "p1" });
    const map = screen.getByTestId("map-preview-dots");
    expect(map).toHaveStyle({ height: "160px" });
    const dots = [...map.querySelectorAll("circle")];
    expect(dots).toHaveLength(3);
    const red = dots.filter(
      (c) => c.getAttribute("fill") !== dots[1].getAttribute("fill"),
    );
    expect(red).toHaveLength(1);
    expect(screen.queryByTestId("tile-map-preview")).toBeNull();
  });
});
