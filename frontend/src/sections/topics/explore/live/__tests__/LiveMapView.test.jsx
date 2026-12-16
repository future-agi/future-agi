import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { MapView } from "../../ConversationMap";
import { semanticCloud } from "../../conversationLayout";
import TopicMap from "../../topic/TopicMap";

const decide = vi.hoisted(() => vi.fn());
vi.mock("../../api/reviewApi", () => ({
  useReviewDecision: () => ({ mutateAsync: decide, isPending: false }),
  useTopicReview: () => ({
    data: {
      items: [
        {
          id: "r1",
          quotes: [{ quote: "Do you price match Amazon?", session_id: "c" }],
        },
      ],
    },
  }),
}));
vi.mock("../../api/topicSessionsApi", () => ({
  useTranscript: () => ({ data: null, isLoading: false }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const reads = vi.hoisted(() => ({ map: null }));
vi.mock("../liveApi", () => ({
  useLiveRead: () => ({ data: reads.map, isLoading: false, isError: false }),
}));

const theme = createTheme({ palette: palette("light"), typography });
const day = (i) => `2026-12-${String(i + 1).padStart(2, "0")}`;
const days = Array.from({ length: 14 }, (_, i) => day(i));
const cluster = (id, extra = {}) => ({
  id,
  topic_id: id,
  name: id,
  kind: "topic",
  color_index: 2,
  size: 100,
  prev_size: 50,
  outcome_mix: { resolved: 60, partial: 0, escalated: 10, unresolved: 30 },
  flags: {},
  lobes: [],
  ...extra,
});
const dots = (clusterId, n, x, extra = {}) =>
  Array.from({ length: n }, (_, i) => ({
    id: `${clusterId}-${i}`,
    cluster_id: clusterId,
    x: x + (i % 4) * 0.2,
    y: (i % 3) * 0.2,
    z: 0,
    day: 12,
    outcome: i % 3 ? "resolved" : "unresolved",
    summary: `${clusterId} summary ${i}`,
    sessions: 90,
    ...extra,
  }));
const payload = {
  layout_version: "v1",
  refreshed_at: "2026-12-14T02:00:00Z",
  meta: {
    lens: "want",
    days,
    sessions_per_point: 90,
    min_dots: 10,
    total: 12480,
    unit_label: { one: "session", many: "sessions" },
    outcome_labels: { resolved: "Resolved", unresolved: "Failed" },
    attr_keys: ["prompt_version"],
    highlights: [
      {
        id: "h1",
        kind: "lobe",
        label: "Refunds: failing part",
        cluster_id: "Refunds",
        lobe_id: "Refunds:fail",
      },
    ],
  },
  clusters: [
    cluster("Refunds", {
      size: 12480,
      lobes: [{ id: "Refunds:fail", name: "Prompt v2.4 part", size: 300 }],
      neighbors: ["Promo code"],
      subtopics: [{ id: "late", name: "Late refund", sessions: 7000 }],
    }),
    cluster("Promo code", { size: 9000 }),
    cluster("sug:1", {
      name: "Price match request",
      kind: "emerging",
      color_index: 1,
      topic_id: null,
      size: 1180,
      since: "Dec 9",
      emerging: {
        review_id: "r1",
        daily: Array.from({ length: 14 }, (_, i) => (i > 8 ? 100 : 0)),
        merge_into: { topic_id: "Promo code", name: "Promo code" },
      },
    }),
    cluster("other", { kind: "other", color_index: 8, topic_id: null }),
  ],
  points: [
    ...dots("Refunds", 6, -6, { lobe_id: "Refunds:fail" }),
    ...dots("Refunds", 6, -7, { sub_topic_id: "late" }).map((p) => ({
      ...p,
      id: `${p.id}-late`,
    })),
    ...dots("Promo code", 10, 0),
    ...dots("sug:1", 6, 6),
    ...dots("other", 5, 3, { placed: true }),
  ],
};
const model = semanticCloud(payload, 7);

const view = (extra = {}) =>
  render(
    <ThemeProvider theme={theme}>
      <MapView
        model={model}
        shown={model.groups.map((g) => g.topic)}
        projectId="p1"
        canWrite
        onOpenTopic={vi.fn()}
        onOpenExample={vi.fn()}
        {...extra}
      />
    </ThemeProvider>,
  );

afterEach(cleanup);

describe("live conversation map", () => {
  it("draws the design's controls, links and legend from the read", () => {
    view();
    expect(
      screen.getByRole("button", { name: "Colour by: Topic" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "3D" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText("12,480 sessions · 1 dot ≈ 90")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Refunds: failing part" }),
    ).toBeInTheDocument();
    for (const mark of ["Suggested", "Other", "Recent", "Failing"])
      expect(screen.getByText(mark)).toBeInTheDocument();
    expect(screen.getByText("Near = similar")).toBeInTheDocument();
    // Labels count sessions, not dots; a suggestion is a callout.
    expect(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/Suggested · 1,180/)).toBeInTheDocument();
  });

  it("puts its controls into the hub's toolbar row", () => {
    const lead = document.createElement("div");
    const end = document.createElement("div");
    document.body.append(lead, end);
    view({ slots: { lead, end } });
    expect(
      within(lead).getByRole("button", { name: "Colour by: Topic" }),
    ).toBeInTheDocument();
    expect(within(end).getByText("· 1 dot ≈ 90")).toBeInTheDocument();
    expect(
      within(end).getByRole("button", { name: "How this map is made" }),
    ).toBeInTheDocument();
    lead.remove();
    end.remove();
  });

  it("colours by how it ended in the project's words", () => {
    view();
    fireEvent.click(screen.getByRole("button", { name: "Colour by: Topic" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "How it ended" }));
    expect(
      screen.getByRole("button", { name: "Colour by: How it ended" }),
    ).toBeInTheDocument();
    const failed = screen.getByRole("button", { name: "Failed" });
    fireEvent.click(failed);
    expect(failed).toHaveAttribute("aria-pressed", "true");
  });

  it("lists the groups by size and opens one", () => {
    view();
    fireEvent.click(screen.getByRole("button", { name: "More map options" }));
    fireEvent.click(
      screen.getByRole("menuitemcheckbox", { name: /List groups/ }),
    );
    const list = screen.getByRole("listbox", { name: "Groups" });
    const rows = within(list).getAllByRole("option");
    expect(rows[0]).toHaveTextContent("Refunds");
    expect(rows[1]).toHaveTextContent("Promo code");
    fireEvent.click(rows[1]);
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    expect(panel).toHaveTextContent("Promo code");
    // The live map keeps its groupings in Group by: no regrouping here.
    expect(
      within(panel).queryByRole("button", { name: /See how these ended/ }),
    ).toBeNull();
  });

  it("offers no topic page for a group of What the AI did", () => {
    const meta = { ...payload.meta, lens: "did" };
    const did = semanticCloud({ ...payload, meta }, 7);
    render(
      <ThemeProvider theme={theme}>
        <MapView
          model={did}
          shown={did.groups.map((g) => g.topic)}
          projectId="p1"
          onOpenTopic={vi.fn()}
        />
      </ThemeProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Promo code, 9,000 sessions" }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    expect(
      within(panel).queryByRole("button", { name: "Open topic" }),
    ).toBeNull();
  });

  it("says how the map is made, with a way to the group settings", () => {
    const onSettings = vi.fn();
    view({ onSettings });
    fireEvent.click(
      screen.getByRole("button", { name: "How this map is made" }),
    );
    const how = screen.getByRole("dialog", { name: "How this map is made" });
    expect(within(how).getAllByRole("listitem")).toHaveLength(7);
    expect(how).toHaveTextContent("Each dot ≈ 90 sessions");
    fireEvent.click(
      within(how).getByRole("button", { name: "Group settings" }),
    );
    expect(onSettings).toHaveBeenCalled();
  });

  it("draws a topic page's topic by subtopic among its faded neighbours", () => {
    view({ size: "topic", topicId: "Refunds" });
    expect(
      screen.getByRole("button", { name: "Colour by: Subtopic" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "2D" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByText("Nearby")).toBeInTheDocument();
    expect(screen.queryByText("Show me")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "More map options" }),
    ).toBeNull();
    expect(screen.getByText("12,480 sessions · 1 dot ≈ 90")).toBeVisible();
    // Only the topic and its nearest topic are drawn.
    expect(screen.queryByText(/Price match request/)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Late refund, 7,000 sessions" }),
    ).toBeInTheDocument();
  });

  it("says when a topic still sorting has no map yet", () => {
    reads.map = { meta: { state: "ok" }, clusters: [], points: [] };
    const page = (sorting) => (
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicMap
            projectId="p1"
            lens="want"
            topicId="t1"
            range={{ end: "2026-12-14T00:00:00Z" }}
            sorting={sorting}
          />
        </ThemeProvider>
      </MemoryRouter>
    );
    const view = render(page(true));
    expect(
      screen.getByText("Map appears when this topic finishes sorting"),
    ).toBeInTheDocument();
    // A sorted topic the map has no dots for leaves the section out.
    view.rerender(page(false));
    expect(screen.queryByText("Map of this topic")).toBeNull();
  });

  it("opens a suggestion with the Review queue's decisions", async () => {
    decide.mockResolvedValue({ topic_id: "t-new" });
    view();
    fireEvent.click(
      screen.getByRole("button", { name: /Price match request, 1,180/ }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Suggested group",
    });
    expect(panel).toHaveTextContent("Sits next to Promo code");
    expect(panel).toHaveTextContent("Do you price match Amazon?");
    expect(
      within(panel).getByRole("img", { name: /Per day/ }),
    ).toBeInTheDocument();
    fireEvent.click(
      within(panel).getByRole("button", { name: "Add as topic" }),
    );
    await vi.waitFor(() => expect(decide).toHaveBeenCalled());
    expect(decide.mock.calls[0][0]).toMatchObject({
      itemId: "r1",
      action: "accept",
    });
  });
});
