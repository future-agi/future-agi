import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import ConversationMap, { MapView } from "../ConversationMap";
import TopicDetailSummary from "../TopicDetailSummary";
import {
  buildClusters,
  HOME,
  layoutClusters,
  makeProjection,
  pointsInBox,
  projectGroup,
  semanticCloud,
  summarizePoints,
} from "../conversationLayout";
import {
  failureSplit,
  mapBuckets,
  mapFields,
  mapVersions,
  regroup,
  selectionCsv,
} from "../mapEvidence";
import { detailMarker, detailTrend, priorCategory } from "../topicDetailData";

const state = vi.hoisted(() => ({ query: {}, releases: [], releaseReads: [] }));
vi.mock("../useRunUnits", () => ({ useRunUnits: () => state.query }));
// The project's releases, as the explainer's charts read them.
vi.mock("src/sections/topics/why/releaseMarkers", async (importOriginal) => ({
  ...(await importOriginal()),
  useReleaseMarkers: (projectId, window) => {
    state.releaseReads.push({ projectId, window });
    return state.releases;
  },
}));

const topics = [
  { id: "returns", name: "Returns", sessions: 2 },
  { id: "orders", name: "Orders", sessions: 1, chips: ["new"] },
];
const categories = [
  ...topics,
  { id: "refund", parent_id: "returns", name: "Refund status", level: 2 },
];
const run = {
  id: "run-one",
  result: {
    categories,
    totals: { daily: { "2026-11-01": 1, "2026-11-03": 2 } },
  },
};
const units = [
  {
    unit_id: "a",
    category_id: "returns",
    sub_category_id: "refund",
    time: "2026-11-01T09:00:00Z",
    facets: { outcome: "resolved" },
    summary: "Refund approved",
  },
  {
    unit_id: "b",
    category_id: "",
    sub_category_id: "refund",
    time: "2026-11-03T13:00:00Z",
    facets: { outcome: "abandoned" },
    summary: "Still waiting",
  },
  {
    unit_id: "c",
    category_id: "orders",
    time: "2026-11-03T14:00:00Z",
    facets: { outcome: "escalated" },
    summary: "Late delivery",
  },
];
const topic = {
  ...topics[0],
  stats: {
    count: 2,
    users: 2,
    cost: 0.125,
    outcomes: { resolved: 1, abandoned: 1 },
    daily: { "2026-11-01": 1, "2026-11-03": 1 },
  },
};
const theme = createTheme({ palette: palette("light"), typography });
const onOpenTopic = vi.fn();
const onOpenExample = vi.fn();
const map = (extra = {}) => (
  <ThemeProvider theme={theme}>
    <ConversationMap
      topics={topics}
      shown={topics}
      run={run}
      onOpenTopic={onOpenTopic}
      onOpenExample={onOpenExample}
      {...extra}
    />
  </ThemeProvider>
);

beforeEach(() => {
  state.query = { data: units };
  onOpenTopic.mockClear();
  onOpenExample.mockClear();
});
afterEach(cleanup);

describe("report conversation layout", () => {
  it("bounds the legend and keeps missing values separate from the long tail", () => {
    const sample = Array.from({ length: 1000 }, (_, i) => ({
      ...units[0],
      unit_id: String(i),
      facets: { attributes: i ? { code_sha: String(i) } : {} },
    }));
    const { groups } = buildClusters(topics, categories, sample);
    const [field] = mapFields(groups);
    const rows = mapBuckets(groups, field);
    expect(rows).toHaveLength(8);
    expect(rows.at(-1)[0]).toBe("Not recorded");
    expect(rows.at(-2)[0]).toBe("Other values");
    expect(rows.flatMap(([, points]) => points)).toHaveLength(1000);
    expect(regroup(groups, field)).toHaveLength(14);
  });

  it("joins live behaviours by assignment, never by rank or the second sample", () => {
    const base = {
      x: 2,
      y: 3,
      z: 1,
      day: 0,
      cluster_id: "returns",
      outcome: "resolved",
      feeling: "satisfied",
    };
    const payload = {
      meta: { days: ["2026-11-01"] },
      clusters: [{ ...topics[0], topic_id: "returns" }],
      points: [
        { ...base, id: "a", links: { did: "looked-up" } },
        { ...base, id: "b", links: {} },
        { ...base, id: "c", matches: false, links: { did: "ignored" } },
      ],
    };
    const actions = [
      { id: "ignored", name: "Unrelated" },
      { id: "looked-up", name: "Checked order" },
    ];
    const { groups } = semanticCloud(payload, 7, false, actions);
    const [field] = mapFields(groups);
    expect(field.id).toBe("behaviour");
    const buckets = regroup(groups, field);
    expect(buckets.map((g) => g.topic.name)).toEqual([
      "Checked order",
      "Not recorded",
    ]);
    expect(buckets[0].points[0]).toMatchObject({
      id: "a",
      source: { topic_id: "returns" },
    });
    expect(groups[0].points[0].x).toBe(2);
    const basic = semanticCloud(payload, 7, true, actions);
    expect(mapFields(basic.groups)).toEqual([]);
    expect(basic.groups[0].points[0].sentiment).toBe("unclear");
  });

  it("compares recorded revisions only within the selected group", () => {
    const sample = Array.from({ length: 120 }, (_, i) => ({
      ...units[0],
      unit_id: String(i),
      time: i < 60 ? units[0].time : units[1].time,
      facets: {
        outcome: i < 50 ? "unresolved" : "resolved",
        attributes: { code_sha: i < 60 ? "a4d87b" : "dc76a0" },
      },
    }));
    const { groups } = buildClusters(topics, categories, sample);
    const comparison = failureSplit(groups[0].points, mapFields(groups));
    expect(comparison).toMatchObject({
      name: "a4d87b",
      n: 60,
      rate: 50 / 60,
      others: 60,
      rest: 0,
    });
    expect(comparison.failing).toHaveLength(50);
    expect(mapVersions(groups[0].points, mapFields(groups))).toMatchObject([
      { date: "2026-11-01", sessions: 60, resolution: 10 / 60 },
      { date: "2026-11-03", sessions: 60, resolution: 1 },
    ]);
    expect(mapVersions(comparison.failing, mapFields(groups))).toEqual([]);
    expect(failureSplit(comparison.failing, mapFields(groups))).toBeUndefined();
  });

  it("exports only selected IDs and metadata with spreadsheet-safe text", () => {
    const { groups } = buildClusters(topics, categories, [
      { ...units[0], unit_id: "=123" },
    ]);
    const csv = selectionCsv(groups[0].points);
    expect(csv).toContain('"\'=123"');
    expect(csv).toContain("Returns");
    expect(csv).not.toContain("Refund approved");
  });

  it("preserves parent assignments, deduplicates by unit, and drops unrelated sessions", () => {
    const model = buildClusters(topics, categories, [
      ...units,
      units[0],
      { unit_id: "e", category_id: "unmapped" },
    ]);
    expect(model.total).toBe(3);
    expect(model.groups).toHaveLength(2);
    expect(summarizePoints(model.groups[0].points)).toMatchObject({
      sessions: 2,
      outcomes: { resolved: 1, unresolved: 1 },
      subtopics: [{ id: "refund", count: 2 }],
    });
    expect(model.days).toEqual(["2026-11-01", "2026-11-03"]);
    expect(buildClusters(topics, categories, [...units].reverse())).toEqual(
      model,
    );
  });

  it("distinguishes an empty selection from an unrestricted report", () => {
    expect(buildClusters(topics, categories, units, []).total).toBe(0);
    expect(
      buildClusters(topics, categories, units, new Set(["a", "c"])).total,
    ).toBe(2);
  });

  it("selects session ids in either drag direction", () => {
    const points = [
      { id: "a", x: 1, y: 2 },
      { id: "b", x: 8, y: 6 },
    ];
    const low = { x: 0, y: 0 };
    const high = { x: 4, y: 4 };
    expect(pointsInBox([{ points }], low, high)).toEqual(new Set(["a"]));
    expect(pointsInBox([{ points }], high, low)).toEqual(new Set(["a"]));
  });

  it("keeps full-sized samples finite in 2D and projected 3D without a WebGL dependency", () => {
    const many = Array.from({ length: 1000 }, (_, i) => ({
      ...units[i % 3],
      unit_id: String(i),
    }));
    const { groups } = buildClusters(topics, categories, many);
    const world = layoutClusters(groups, 320, 360);
    const flat = makeProjection(HOME, 320, 360, false);
    const depth = makeProjection(HOME, 320, 360, true);
    const projected = world.flatMap((g) => projectGroup(g, depth).points);
    expect(projected).toHaveLength(1000);
    expect(
      projected.every(({ x, y }) => Number.isFinite(x) && Number.isFinite(y)),
    ).toBe(true);
    expect(flat(0, 0, 1)).toEqual(flat(0, 0, 5));
    expect(depth(0, 0, 1)).not.toEqual(depth(0, 0, 5));
  });
});

describe("conversation map", () => {
  it("follows a topic through tools and opens the original evidence", () => {
    state.query.data = units.map((u, i) => ({
      ...u,
      facets: {
        ...u.facets,
        attributes: { tool_name: i === 1 ? "refund.lookup" : "status" },
      },
    }));
    render(map());
    fireEvent.click(
      screen.getByRole("button", { name: "Returns, 2 sessions" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Follow by tool called" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent("2 selected");
    fireEvent.click(
      screen.getByRole("button", { name: "refund.lookup, 1 session" }),
    );
    expect(screen.getByText("Still waiting")).toBeVisible();
    expect(screen.queryByText("Late delivery")).toBeNull();
    expect(screen.queryByRole("button", { name: "Open topic" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /View session/ }));
    expect(onOpenExample).toHaveBeenCalledWith(topics[0], "b");
    fireEvent.click(
      screen.getByRole("button", { name: "Follow back to topics" }),
    );
    expect(screen.getByRole("status")).toHaveTextContent("1 selected");
    fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(screen.getByRole("status")).toHaveTextContent("3 mapped");
  });

  it("limits failure selections to the displayed samples", () => {
    render(map());
    fireEvent.click(
      screen.getByRole("button", { name: "Returns, 2 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select 1 on map" }));
    expect(screen.getByRole("status")).toHaveTextContent("1 selected");
    fireEvent.click(screen.getByRole("button", { name: "Returns, 1 session" }));
    expect(screen.getByText("Still waiting")).toBeVisible();
    expect(screen.queryByText("Refund approved")).toBeNull();
    expect(screen.queryByText("Late delivery")).toBeNull();
  });

  it("opens only the selected cluster's evidence and topic", () => {
    render(map());
    fireEvent.click(
      screen.getByRole("button", { name: "Returns, 2 sessions" }),
    );
    const panel = within(
      screen.getByRole("complementary", { name: "Cluster details" }),
    );
    expect(panel.getByText("50% resolved")).toBeInTheDocument();
    expect(panel.queryByText("Late delivery")).toBeNull();
    fireEvent.click(panel.getAllByRole("button", { name: /View session/ })[0]);
    expect(onOpenExample).toHaveBeenCalledWith(topics[0], "a");
    fireEvent.click(panel.getByRole("button", { name: "Open topic" }));
    expect(onOpenTopic).toHaveBeenCalledWith(topics[0]);
    fireEvent.keyDown(panel.getByRole("button", { name: "Close cluster" }), {
      key: "Escape",
    });
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  it("limits all controls and examples to the active topic and session filters", () => {
    const view = render(map({ shown: [topics[0]], unitIds: ["b", "c"] }));
    expect(screen.getByText(/1 mapped/)).toBeInTheDocument();
    expect(screen.queryByText("Orders")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Most unresolved/ }));
    expect(screen.getByText("Still waiting")).toBeInTheDocument();
    expect(screen.queryByText("Refund approved")).toBeNull();
    view.rerender(map({ unitIds: [] }));
    expect(screen.getByText("No sessions to map")).toBeInTheDocument();
    expect(screen.queryByText("Still waiting")).toBeNull();
  });

  it("supports flat mode and exposes the time selection to the keyboard", () => {
    render(map());
    fireEvent.click(screen.getByRole("button", { name: "2D" }));
    expect(screen.getByRole("button", { name: "2D" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.change(screen.getByRole("slider"), { target: { value: "0" } });
    expect(screen.getByText(/1 mapped/)).toBeInTheDocument();
    expect(screen.queryByText("Orders")).toBeNull();
  });

  it("draws the project's recorded releases on the scrubber, and jumps to one", () => {
    state.releases = [
      { id: "m1", name: "Prompt v2.4", t: Date.parse("2026-11-01T08:00:00Z") },
    ];
    state.releaseReads = [];
    const releasesOf = {
      projectId: "p1",
      start: "2026-10-21T00:00:00.000Z",
      end: "2026-11-04T00:00:00.000Z",
    };
    render(
      <ThemeProvider theme={theme}>
        <MapView
          model={buildClusters(topics, categories, units)}
          shown={topics}
          onOpenTopic={onOpenTopic}
          releasesOf={releasesOf}
        />
      </ThemeProvider>,
    );
    // Read over the map's own days.
    expect(state.releaseReads.at(-1)).toEqual({
      projectId: "p1",
      window: { start: releasesOf.start, end: releasesOf.end },
    });
    const ticks = screen.getByTestId("map-release-ticks");
    const tick = within(ticks).getByText("Prompt v2.4 · Nov 1");
    const slider = screen.getByRole("slider", {
      name: "Include sessions through",
    });
    expect(slider).toHaveAttribute("aria-valuetext", "Nov 3");
    fireEvent.click(tick);
    // The scrubber moves to the release's day.
    expect(slider).toHaveAttribute("aria-valuetext", "Nov 1");
    state.releases = [];
  });

  it("draws no release ticks for a map with no project", () => {
    state.releases = [
      { id: "m1", name: "Prompt v2.4", t: Date.parse("2026-11-01T08:00:00Z") },
    ];
    render(map());
    expect(screen.queryByTestId("map-release-ticks")).toBeNull();
    state.releases = [];
  });

  it("does not expose cached sessions in loading or error states", () => {
    const refetch = vi.fn();
    state.query = { data: units, isLoading: true };
    const view = render(map());
    expect(
      screen.getByLabelText("Loading conversation map"),
    ).toBeInTheDocument();
    state.query = { data: units, isError: true, refetch };
    view.rerender(map());
    expect(screen.queryByText("Returns")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalled();
  });
});

describe("topic overview trend", () => {
  it("draws a first-seen marker only with the topic's complete sample", () => {
    const versioned = {
      ...run,
      settings: { attributes: [{ key: "prompt_version" }] },
    };
    const rows = units.map((u, i) => ({
      ...u,
      facets: { ...u.facets, attributes: { prompt_version: i ? "v2" : "v1" } },
    }));
    expect(detailMarker(topic, versioned, rows.slice(0, 1))).toBeNull();
    state.query = { data: rows };
    render(
      <ThemeProvider theme={theme}>
        <TopicDetailSummary topic={topic} run={versioned} />
      </ThemeProvider>,
    );
    expect(screen.getByText("Prompt v2 · first seen Nov 3")).toBeVisible();
  });

  it("uses only prior evidence for the same project, report and category", () => {
    const current = {
      project_id: "p",
      config_id: "c",
      result: { changes: { previous_run_id: "prior" } },
    };
    const data = {
      id: "prior",
      project_id: "p",
      config_id: "c",
      status: "completed",
      result: { categories: [topic] },
    };
    const cache = { data, status: "success", dataUpdatedAt: Date.now() };
    expect(priorCategory(current, topic, cache)).toBe(topic);
    expect(
      priorCategory(current, topic, { ...cache, status: "error" }),
    ).toBeNull();
    expect(
      priorCategory(current, topic, {
        ...cache,
        data: { ...data, project_id: "other" },
      }),
    ).toBeNull();
    expect(
      priorCategory(current, topic, { ...cache, dataUpdatedAt: 0 }),
    ).toBeNull();
  });
  it("leaves gaps on quiet days and omits rates when only partial evidence remains", () => {
    expect(detailTrend(topic, run, units)).toEqual([
      { day: "2026-11-01", sessions: 1, resolution: 1 },
      { day: "2026-11-02", sessions: 0, resolution: null },
      { day: "2026-11-03", sessions: 1, resolution: 0 },
    ]);
    expect(
      detailTrend(topic, run, units.slice(0, 1)).at(-1).resolution,
    ).toBeNull();
    expect(
      detailTrend({ ...topic, id: "refund", level: 2 }, run, units).at(-1)
        .resolution,
    ).toBe(0);
  });

  it("shows real daily resolutions and the run's per-session cost without re-dividing", () => {
    render(
      <ThemeProvider theme={theme}>
        <TopicDetailSummary topic={topic} run={run} />
      </ThemeProvider>,
    );
    expect(screen.getByText("Resolution rate over time")).toBeInTheDocument();
    expect(screen.getByText("$0.13")).toBeInTheDocument();
    expect(
      within(screen.getByLabelText("Topic metrics")).getByText("50%"),
    ).toBeInTheDocument();
    const slider = screen.getByRole("slider", {
      name: "Inspect daily sessions",
    });
    expect(slider).toHaveAttribute(
      "aria-valuetext",
      "Nov 3 · 1 session · 0% resolved",
    );
    fireEvent.keyDown(slider, { key: "ArrowLeft" });
    expect(slider).toHaveAttribute("aria-valuetext", "Nov 2 · 0 sessions");
  });
});
