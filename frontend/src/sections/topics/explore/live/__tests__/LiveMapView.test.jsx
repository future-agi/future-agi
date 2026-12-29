import React from "react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { MapView } from "../../ConversationMap";
import { semanticCloud } from "../../conversationLayout";
import TopicMap from "../../topic/TopicMap";
import { refund } from "src/sections/projects/TracesDrawer/reading/__tests__/conversations";
import { readingQuery } from "../../api/topicSessionsApi";
import MapTranscript from "../MapTranscript";
import { MapLabel, PointCard } from "../MapMarks";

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
// The screen a conversation is read in has its own tests.
const shown = vi.hoisted(() => ({ screen: vi.fn() }));
vi.mock("src/sections/projects/TracesDrawer/TracesDrawer", () => ({
  default: (props) => {
    shown.screen(props);
    return (
      <div role="dialog" aria-label="Conversation">
        <button type="button" onClick={props.onClose}>
          Close the screen
        </button>
      </div>
    );
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
const reads = vi.hoisted(() => ({ map: null, error: null, refetch: () => {} }));
vi.mock("../liveApi", () => ({
  useLiveRead: () => ({
    data: reads.map,
    isLoading: false,
    isError: Boolean(reads.error),
    error: reads.error,
    refetch: reads.refetch,
  }),
}));
// The map's explain read: each test says what the server answers.
const explained = vi.hoisted(() => ({ data: null, asked: [] }));
vi.mock("../mapExplainApi", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useMapExplain: (args) => {
      if (args.target) explained.asked.push(args);
      return { data: args.target ? explained.data : null, isLoading: false };
    },
  };
});
const edits = vi.hoisted(() => ({ post: vi.fn(), units: vi.fn() }));
vi.mock("../../api/editsApi", async (importOriginal) => ({
  ...(await importOriginal()),
  postTopicEdit: edits.post,
}));
vi.mock("../../api/topicApi", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchTopicUnits: edits.units,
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
    cluster("Promo code", {
      size: 9000,
      outcome_mix: {
        resolved: 5400,
        partial: 0,
        escalated: 900,
        unresolved: 2700,
      },
    }),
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

// The map keeps its camera per project for the session: each view here is
// a project of its own, so no test starts where another left the camera.
let projects = 0;
const view = (extra = {}) => {
  projects += 1;
  return render(
    <ThemeProvider theme={theme}>
      <MapView
        model={model}
        shown={model.groups.map((g) => g.topic)}
        projectId={`p${projects}`}
        canWrite
        onOpenTopic={vi.fn()}
        onOpenExample={vi.fn()}
        {...extra}
      />
    </ThemeProvider>,
    { wrapper: MemoryRouter },
  );
};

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

  it("lists the groups by size and opens one", async () => {
    view();
    fireEvent.click(screen.getByRole("button", { name: "More map options" }));
    fireEvent.click(
      screen.getByRole("menuitemcheckbox", { name: /List groups/ }),
    );
    const list = screen.getByRole("listbox", { name: "Groups" });
    const rows = within(list).getAllByRole("option");
    expect(rows[0]).toHaveTextContent("Refunds");
    expect(rows[1]).toHaveTextContent("Promo code");
    // Focus moves into the list once the menu has closed, so the arrows
    // move through it straight away.
    await waitFor(() => expect(rows[0]).toHaveFocus());
    fireEvent.keyDown(rows[0], { key: "ArrowDown" });
    expect(rows[1]).toHaveFocus();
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

  it("lists each group's change as its panel words it", () => {
    const groupOf = (id, extra) => ({
      ...payload.clusters.find((c) => c.id === id),
      ...extra,
    });
    const weeks = semanticCloud(
      {
        ...payload,
        clusters: [
          groupOf("Refunds", { size: 150, prev_size: 100 }),
          // Only a part of last week is there: no growth, and nothing new.
          groupOf("Promo code", {
            size: 84,
            prev_size: 36,
            flags: { part_before: true },
          }),
          groupOf("other", { size: 9, prev_size: 0 }),
        ],
        points: payload.points.filter((p) => p.cluster_id !== "sug:1"),
      },
      7,
    );
    view({ model: weeks, shown: weeks.groups.map((g) => g.topic) });
    fireEvent.click(screen.getByRole("button", { name: "More map options" }));
    fireEvent.click(
      screen.getByRole("menuitemcheckbox", { name: /List groups/ }),
    );
    const list = screen.getByRole("listbox", { name: "Groups" });
    expect(
      within(list)
        .getAllByRole("option")
        .map((option) => option.title.split(" · ").at(-1)),
    ).toEqual(["+50%", "–", "–"]);
  });

  it("gives a group's panel its exact size, change and outcomes", () => {
    view();
    fireEvent.click(
      screen.getByRole("button", { name: "Promo code, 9,000 sessions" }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    // The design keeps the share in the count's tooltip, so the change
    // against last week stays on the first line: 9,000 against 50.
    expect(panel).toHaveTextContent("9,000 sessions");
    expect(
      within(panel).getByText("sessions", { exact: false }),
    ).toHaveAttribute("title", "72% of all sessions this week");
    expect(panel).toHaveTextContent("+17900% vs last week");
    // The server's mix: 30% unresolved and 10% escalated failed.
    expect(
      within(panel).getByRole("img", { name: /Resolved 60%/ }),
    ).toBeInTheDocument();
    expect(within(panel).queryByText("Map only")).toBeNull();
  });

  // Where AI falls short draws only sessions a topic holds: the server's share
  // is of those, and the panel called it a share of all sessions.
  it("takes a shortfall's share of every session, as its table does", () => {
    const meta = { ...payload.meta, lens: "short", total_all: 100000 };
    const clusters = payload.clusters.map((c) => ({ ...c, share: 0.72 }));
    const short = semanticCloud({ ...payload, meta, clusters }, 7);
    view({ model: short, shown: short.groups.map((g) => g.topic) });
    fireEvent.click(
      screen.getByRole("button", { name: "Promo code, 9,000 sessions" }),
    );
    expect(
      within(
        screen.getByRole("complementary", { name: "Cluster details" }),
      ).getByText("sessions", { exact: false }),
    ).toHaveAttribute("title", "9% of all sessions this week");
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
      { wrapper: MemoryRouter },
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
    expect(within(panel).getByText("Map only")).toBeInTheDocument();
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
    // As long as a new session may take to be sorted.
    expect(how).toHaveTextContent(
      /next to their group within about 15 minutes/,
    );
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
    expect(screen.queryByRole("button", { name: "Select" })).toBeNull();
    // The topic page's map keeps the ⋯ menu, as the design's does.
    expect(
      screen.getByRole("button", { name: "More map options" }),
    ).toBeInTheDocument();
    expect(screen.getByText("12,480 sessions · 1 dot ≈ 90")).toBeVisible();
    // Only the topic and its nearest topic are drawn.
    expect(screen.queryByText(/Price match request/)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Late refund, 7,000 sessions" }),
    ).toBeInTheDocument();
  });

  it("rings a topic page's own failing part, never a nearby topic's", () => {
    view({ size: "topic", topicId: "Refunds" });
    expect(screen.getByText("Failing")).toBeInTheDocument();
    cleanup();
    const clusters = payload.clusters.map((c) =>
      c.id === "Promo code" ? { ...c, neighbors: ["Refunds"] } : c,
    );
    const nearby = semanticCloud({ ...payload, clusters }, 7);
    view({ size: "topic", topicId: "Promo code", model: nearby });
    expect(screen.getByText("Nearby")).toBeInTheDocument();
    expect(screen.queryByText("Failing")).toBeNull();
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

  it("says why the topic's map could not be drawn, with Refresh", () => {
    const refetch = vi.fn();
    reads.error = { message: "The map is still being built." };
    reads.refetch = refetch;
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicMap
            projectId="p1"
            lens="want"
            topicId="t1"
            range={{ end: "2026-12-14T00:00:00Z" }}
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    expect(screen.getByText("Map of this topic")).toBeVisible();
    expect(
      screen.getByText(
        "The map could not be drawn: the map is still being built.",
      ),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(refetch).toHaveBeenCalled();
    reads.error = null;
  });

  it("leaves the topic's map out for a grouping of the project's own", () => {
    reads.map = { meta: { state: "ok" }, clusters: [], points: [] };
    render(
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <TopicMap
            projectId="p1"
            lens="lens-9"
            topicId="t1"
            range={{ end: "2026-12-14T00:00:00Z" }}
            sorting
          />
        </ThemeProvider>
      </MemoryRouter>,
    );
    expect(screen.queryByText(/Map appears/)).toBeNull();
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
    await vi.waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Added “Price match request” to What users want · sorting 30 days",
        expect.objectContaining({ variant: "success" }),
      ),
    );
    // map.js:953,1231: at once the island is the new topic, still sorting
    // in: a solid ring and "Sorting", no longer a suggestion to add again.
    const island = () =>
      screen.getByRole("button", { name: /^Price match request, 1,180/ });
    await vi.waitFor(() => expect(island()).toHaveTextContent("Sorting"));
    const label = island();
    expect(label).not.toHaveTextContent("Suggested");
    const ring = document.querySelector('g[data-kind="added"] circle');
    expect(ring).not.toBeNull();
    expect(ring.getAttribute("stroke-dasharray")).toBeNull();
    fireEvent.click(label);
    expect(
      screen.queryByRole("complementary", { name: "Suggested group" }),
    ).toBeNull();
  });

  it("offers the three decisions, with Review under More actions", () => {
    const onOpenTopic = vi.fn();
    view({ onOpenTopic });
    fireEvent.click(
      screen.getByRole("button", { name: /Price match request, 1,180/ }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Suggested group",
    });
    for (const name of ["Add as topic", "Merge into", "Ignore"])
      expect(within(panel).getByRole("button", { name })).toBeVisible();
    expect(
      within(panel).queryByRole("button", { name: "Open in Review" }),
    ).toBeNull();
    fireEvent.click(
      within(panel).getByRole("button", { name: "More actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Open in Review" }));
    // LiveMap opens Review focused on an emerging topic's review item.
    expect(onOpenTopic).toHaveBeenCalledWith(
      expect.objectContaining({
        emerging: expect.objectContaining({ review_id: "r1" }),
      }),
    );
  });

  it("ignores a suggestion with an Undo that reopens it", async () => {
    decide.mockReset();
    decide.mockResolvedValue({});
    enqueueSnackbar.mockClear();
    view();
    fireEvent.click(
      screen.getByRole("button", { name: /Price match request, 1,180/ }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Ignore" }));
    // The design's sentence: what happens to its sessions, and to it.
    const ignored =
      "Ignored “Price match request”. Its sessions stay under Other, and it will not be suggested again unless it doubles.";
    await vi.waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(ignored, expect.anything()),
    );
    expect(decide.mock.calls[0][0]).toMatchObject({ action: "ignore" });
    // The island leaves the map at once, before the map reads again: its
    // dots stay, as Other.
    expect(
      screen.queryByRole("button", { name: /Price match request, 1,180/ }),
    ).toBeNull();
    const [, options] = enqueueSnackbar.mock.calls.find(
      ([text]) => text === ignored,
    );
    render(options.action("toast-1"));
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await vi.waitFor(() =>
      expect(decide.mock.calls[1][0]).toMatchObject({ action: "reopen" }),
    );
    // Undone, it is an island again at once.
    await vi.waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Price match request, 1,180/ }),
      ).toBeInTheDocument(),
    );
  });

  it("merges a suggestion, the topic it sits next to first", async () => {
    decide.mockReset();
    decide.mockResolvedValue({});
    view();
    fireEvent.click(
      screen.getByRole("button", { name: /Price match request, 1,180/ }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^Merge into/ }));
    const menu = screen.getByRole("menu", { name: "Merge into" });
    const rows = within(menu).getAllByRole("menuitem");
    expect(rows[0]).toHaveTextContent("Promo code");
    expect(rows[1]).toHaveTextContent("Refunds");
    // The suggested topic is listed once, under Suggested.
    expect(
      rows.filter((row) => row.textContent.startsWith("Promo code")),
    ).toHaveLength(1);
    fireEvent.click(rows[0]);
    await vi.waitFor(() =>
      expect(decide).toHaveBeenCalledWith(
        expect.objectContaining({ action: "merge", into: "Promo code" }),
      ),
    );
  });

  it("names the map from its answer line", () => {
    const meta = { ...payload.meta, answer: { text: "Refunds · 30% failed" } };
    const named = semanticCloud({ ...payload, meta }, 7);
    render(
      <ThemeProvider theme={theme}>
        <MapView
          model={named}
          shown={named.groups.map((g) => g.topic)}
          onOpenTopic={vi.fn()}
        />
      </ThemeProvider>,
    );
    expect(
      screen.getByRole("group", { name: "Refunds · 30% failed" }),
    ).toBeInTheDocument();
  });

  it("steps through the groups by size with Tab", () => {
    view();
    const map = screen.getByRole("group", { name: "Conversation map" });
    fireEvent.keyDown(map, { key: "Tab" });
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    expect(panel).toHaveTextContent("Refunds");
    fireEvent.keyDown(map, { key: "Tab" });
    expect(
      screen.getByRole("complementary", { name: "Cluster details" }),
    ).toHaveTextContent("Promo code");
  });

  it("says which group the keyboard is on, and Enter leads into its panel and Escape back", () => {
    view();
    const map = screen.getByRole("group", { name: "Conversation map" });
    const said = () => map.querySelector("[aria-live]").textContent;
    const panel = () =>
      screen.queryByRole("complementary", { name: "Cluster details" });
    const press = (key) => fireEvent.keyDown(document.activeElement, { key });
    expect(map).toHaveAccessibleDescription(/Enter opens the one you are on/);
    map.focus();
    // Nothing to open yet.
    press("Enter");
    expect(panel()).toBeNull();
    press("Tab");
    expect(said()).toBe(
      "Refunds, 12,480 sessions, 100% of all, 0% failed, group 1 of 4",
    );
    press("Tab");
    // The panel says 72% in its tooltip and 40% failed in its bar.
    expect(said()).toBe(
      "Promo code, 9,000 sessions, 72% of all, 40% failed, group 2 of 4",
    );
    press("Enter");
    expect(panel()).toHaveFocus();
    expect(panel()).toHaveTextContent("Promo code");
    press("Escape");
    expect(panel()).toBeNull();
    expect(map).toHaveFocus();
    // The one that was closed is still the one the keyboard is on.
    press("Enter");
    expect(panel()).toHaveFocus();
    expect(panel()).toHaveTextContent("Promo code");
    fireEvent.click(screen.getByRole("button", { name: "Close cluster" }));
    expect(map).toHaveFocus();
    press("Tab");
    expect(said()).toMatch(/^Price match request, suggested, 1,180 sessions/);
  });

  it("flies to a group on Tab, but not on a topic page's map", () => {
    // A camera flight runs on animation frames: count the ones asked for.
    const frames = vi.fn(() => 1);
    vi.stubGlobal("requestAnimationFrame", frames);
    vi.stubGlobal("cancelAnimationFrame", vi.fn());
    const tab = (extra) => {
      const shown = view(extra);
      frames.mockClear();
      const map = screen.getByRole("group", { name: "Conversation map" });
      fireEvent.keyDown(map, { key: "Tab" });
      const flights = frames.mock.calls.length;
      shown.unmount();
      return flights;
    };
    expect(tab({})).toBeGreaterThan(0);
    expect(tab({ size: "topic", topicId: "Refunds" })).toBe(0);
    vi.unstubAllGlobals();
  });

  it("shows a group's card over its label", () => {
    view();
    fireEvent.mouseEnter(
      screen.getByRole("button", { name: "Promo code, 9,000 sessions" }),
    );
    expect(
      screen.getByText("Click to see what this group means."),
    ).toBeInTheDocument();
    expect(screen.getByText(/9,000 sessions · \d+% failed/)).toBeVisible();
  });

  it("keeps the labels in place while one is hovered, so a click lands", () => {
    view();
    const names = ["Promo code, 9,000 sessions", "Refunds, 12,480 sessions"];
    const labels = () =>
      names.map((name) => screen.getByRole("button", { name }));
    const spots = () =>
      labels().map((label) => {
        const style = window.getComputedStyle(label);
        return `${style.left} ${style.top}`;
      });
    const before = spots();
    for (const label of labels()) {
      fireEvent.mouseEnter(label);
      expect(spots()).toEqual(before);
      fireEvent.focus(label);
      expect(spots()).toEqual(before);
      fireEvent.mouseLeave(label);
    }
  });

  it("shows what the AI did from the map before the panel's read", () => {
    explained.data = null;
    const linked = semanticCloud(
      {
        ...payload,
        clusters: payload.clusters.map((c) =>
          c.id === "Promo code"
            ? {
                ...c,
                links: [
                  { lens: "short", cluster_id: "s1", name: "Tool failed" },
                  { lens: "did", cluster_id: "d1", name: "Looked it up" },
                  { lens: "did", cluster_id: "other", name: "Other" },
                ],
              }
            : c,
        ),
      },
      7,
    );
    view({ model: linked, shown: linked.groups.map((g) => g.topic) });
    fireEvent.click(
      screen.getByRole("button", { name: "Promo code, 9,000 sessions" }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    expect(within(panel).getByText("What the AI did")).toBeInTheDocument();
    expect(within(panel).getByText("Looked it up")).toBeInTheDocument();
    expect(within(panel).queryByText("Tool failed")).toBeNull();
  });

  it("opens a Show me link's failing part in its own panel", () => {
    view();
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds: failing part" }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    expect(
      within(panel).getByRole("heading", { name: "Prompt v2.4 part" }),
    ).toBeInTheDocument();
  });

  // On the first real sessions the only Show me link, clicked after another
  // group, left 16 of the part's 42 dots on the screen round an empty circle.
  it.each(["3D", "2D"])(
    "keeps most of a wide group on the map in %s, click after click",
    (dim) => {
      const frame = { width: 1198, height: 457 };
      const observers = new Set();
      vi.stubGlobal(
        "ResizeObserver",
        class {
          constructor(callback) {
            this.callback = callback;
          }

          observe() {
            observers.add(this.callback);
          }

          disconnect() {
            observers.delete(this.callback);
          }
        },
      );
      // Flights are cuts, so the camera is where it ends at once.
      vi.stubGlobal("matchMedia", (query) => ({
        matches: query.includes("reduce"),
        addListener: () => {},
        removeListener: () => {},
        addEventListener: () => {},
        removeEventListener: () => {},
      }));
      const box = (key, value) =>
        vi.spyOn(HTMLElement.prototype, key, "get").mockImplementation(value);
      const spies = [
        box("clientWidth", () => frame.width),
        box("clientHeight", () => frame.height),
      ];
      onTestFinished(() => {
        spies.forEach((spy) => spy.mockRestore());
        vi.unstubAllGlobals();
      });
      // Forty dots from end to end of the map, and as deep as it is wide.
      const wide = Array.from({ length: 40 }, (_, i) => ({
        ...dots("Wide", 1, 0)[0],
        id: `wide-${i}`,
        x: 9 * Math.cos(i * 2.4) * Math.sqrt(i / 40),
        y: 5 * Math.sin(i * 2.4) * Math.sqrt(i / 40),
        z: 8 * Math.cos(i * 1.7),
        lobe_id: i % 2 ? "Wide:fail" : null,
      }));
      const lobe = { id: "Wide:fail", name: "Broken code", size: 20 };
      const spread = semanticCloud(
        {
          ...payload,
          meta: {
            ...payload.meta,
            highlights: [
              {
                id: "h1",
                kind: "lobe",
                label: "Wide: failing part",
                cluster_id: "Wide",
                lobe_id: "Wide:fail",
              },
            ],
          },
          clusters: [
            ...payload.clusters,
            cluster("Wide", {
              size: 40,
              radius: 4,
              lobes: [{ ...lobe, radius: 4, scattered: true }],
            }),
          ],
          points: [...payload.points, ...wide],
        },
        7,
      );
      view({ model: spread, shown: spread.groups.map((g) => g.topic) });
      const narrow = (width) => {
        frame.width = width;
        act(() => observers.forEach((resized) => resized()));
      };
      const onMap = () => {
        const all = [...document.querySelectorAll('g[data-kind="topic"]')].map(
          (group) =>
            [...group.querySelectorAll("path")].flatMap((path) => [
              ...(path.getAttribute("d") ?? "").matchAll(
                /M(-?[\d.]+),(-?[\d.]+)h0\.01/g,
              ),
            ]),
        );
        const own = all.find((found) => found.length === 40);
        const inside = own.filter(
          ([, x, y]) =>
            Number(x) >= 0 &&
            Number(x) <= frame.width &&
            Number(y) >= 0 &&
            Number(y) <= frame.height,
        );
        return inside.length / own.length;
      };
      fireEvent.click(screen.getByRole("button", { name: dim }));
      fireEvent.click(
        screen.getByRole("button", { name: "Promo code, 9,000 sessions" }),
      );
      // Its panel opens beside the map and narrows it.
      narrow(886);
      const showMe = { name: "Wide: failing part" };
      for (let i = 0; i < 3; i += 1) {
        fireEvent.click(screen.getByRole("button", showMe));
        expect(onMap()).toBeGreaterThanOrEqual(0.75);
      }
      // A map narrowed after the flight frames the group again, until the
      // person moves it.
      narrow(560);
      expect(onMap()).toBeGreaterThanOrEqual(0.75);
      const map = screen.getByRole("group", { name: "Conversation map" });
      for (let i = 0; i < 6; i += 1) fireEvent.keyDown(map, { key: "+" });
      expect(onMap()).toBeLessThan(0.75);
      narrow(886);
      expect(onMap()).toBeLessThan(0.75);
    },
  );

  it("hides Other from ⋯ and keeps 2D after a remount", () => {
    const keep = () =>
      render(
        <ThemeProvider theme={theme}>
          <MapView
            model={model}
            shown={model.groups.map((g) => g.topic)}
            projectId="p-keep"
            onOpenTopic={vi.fn()}
          />
        </ThemeProvider>,
        { wrapper: MemoryRouter },
      );
    const first = keep();
    fireEvent.click(screen.getByRole("button", { name: "More map options" }));
    expect(
      screen.getByRole("menuitemcheckbox", { name: /Slow spin/ }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: /Other/ }));
    expect(screen.queryByText("Other")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "2D" }));
    first.unmount();
    keep();
    expect(screen.getByRole("button", { name: "2D" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("colours by any attribute from a searchable list, story one first", () => {
    const meta = {
      ...payload.meta,
      attr_keys: ["prompt_version", "metadata.channel"],
      story_key: "prompt_version",
    };
    const attrs = semanticCloud({ ...payload, meta }, 7);
    render(
      <ThemeProvider theme={theme}>
        <MapView
          model={attrs}
          shown={attrs.groups.map((g) => g.topic)}
          onOpenTopic={vi.fn()}
        />
      </ThemeProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Colour by: Topic" }));
    fireEvent.click(screen.getByRole("menuitem", { name: /Any attribute/ }));
    const picker = screen.getByLabelText("Colour by an attribute");
    expect(within(picker).getByText("Suggested")).toBeInTheDocument();
    expect(within(picker).getByText("All")).toBeInTheDocument();
    fireEvent.change(within(picker).getByLabelText("Find an attribute"), {
      target: { value: "chan" },
    });
    expect(
      within(picker).queryByRole("menuitem", { name: "Prompt version" }),
    ).toBeNull();
    fireEvent.click(within(picker).getByRole("menuitem", { name: "Channel" }));
    expect(
      screen.getByRole("button", { name: "Colour by: Channel" }),
    ).toBeInTheDocument();
  });

  it("suggests every story attribute and marks the story's value", () => {
    const meta = {
      ...payload.meta,
      attr_keys: ["country", "prompt_version", "repo_language"],
      story_key: "prompt_version",
      story_keys: ["prompt_version", "repo_language"],
      story_values: { prompt_version: "v2.4" },
    };
    const story = semanticCloud(
      {
        ...payload,
        meta,
        points: payload.points.map((p, i) => ({
          ...p,
          attrs: { prompt_version: i % 2 ? "v2.4" : "v2.3", country: "US" },
        })),
      },
      7,
    );
    render(
      <ThemeProvider theme={theme}>
        <MapView
          model={story}
          shown={story.groups.map((g) => g.topic)}
          onOpenTopic={vi.fn()}
        />
      </ThemeProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: "Colour by: Topic" }));
    fireEvent.click(screen.getByRole("menuitem", { name: /Any attribute/ }));
    const picker = screen.getByLabelText("Colour by an attribute");
    const rows = within(picker)
      .getAllByRole("menuitem")
      .map((row) => row.textContent);
    // Both story attributes lead, in the story's order.
    expect(rows.slice(0, 2)).toEqual(["Prompt version", "Repo language"]);
    fireEvent.click(
      within(picker).getByRole("menuitem", { name: "Prompt version" }),
    );
    const marked = document.querySelector("[data-story='true']");
    expect(marked).toHaveTextContent("Prompt v2.4");
  });

  it("colours by day with the first and last day on a gradient", () => {
    view();
    // The timeline names the days too: the legend adds one of each.
    const count = (text) => screen.queryAllByText(text).length;
    const before = [count("Dec 1"), count("Dec 14")];
    fireEvent.click(screen.getByRole("button", { name: "Colour by: Topic" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Day" }));
    expect(
      screen.getByRole("button", { name: "Colour by: Day" }),
    ).toBeInTheDocument();
    const after = [count("Dec 1"), count("Dec 14")];
    expect(after).toEqual([before[0] + 1, before[1] + 1]);
  });
});

// What the map's explain read says about Refunds.
const refunds = {
  kind: "cluster",
  cluster_id: "Refunds",
  name: "Refunds",
  definition: "Asks where a refund is",
  keywords: [
    { term: "send the refund", here: 0.4, rest: 0.05, lift: 8 },
    { term: "tool said pending", here: 0.3, rest: 0.02, lift: 15 },
    { term: "third phrase", here: 0.2, rest: 0.02, lift: 10 },
  ],
  stands_out: [
    {
      key: "prompt_version",
      label: "Prompt version",
      v: "v2.4",
      v_label: "Prompt v2.4",
      share: 0.9,
      rest: 0.3,
      lift: 3,
      bad_here: 0.4,
      bad_rest: 0.125,
      kind: "fails",
    },
  ],
  typical: [
    {
      unit_id: "Refunds-1",
      summary: "Asked when the refund arrives",
      outcome: "resolved",
      day: 12,
      day_label: "Dec 13",
    },
  ],
  edge_cases: [
    {
      unit_id: "Refunds-2",
      summary: "Asked to change the address",
      outcome: "unresolved",
      day: 12,
      day_label: "Dec 13",
      closer_to: { cluster_id: "Promo code", name: "Promo code" },
      reason: "Sits nearer Promo code",
    },
  ],
  neighbors: [
    {
      cluster_id: "Promo code",
      name: "Promo code",
      sessions: 9000,
      diff: [{ label: "Unresolved", here: "33%", there: "30%" }],
      keywords: ["coupon"],
    },
  ],
  links: [
    {
      lens: "did",
      cluster_id: "looked-up",
      name: "Looked up and answered",
      share: 0.58,
    },
  ],
  actions: {
    topic_route: { lens: "want", topic_id: "Refunds" },
    why_query: {
      metric: "resolution_rate",
      topic_id: "Refunds",
      lens: "want",
    },
    can_rename: true,
    can_split: true,
    can_merge: true,
    split: [
      { name: "Prompt v2.4 part", unit_ids: ["Refunds-0"], sessions: 300 },
      { name: "Rest of Refunds", unit_ids: ["Refunds-1"], sessions: 12180 },
    ],
    merge_targets: [
      {
        cluster_id: "Promo code",
        topic_id: "Promo code",
        name: "Promo code",
        sessions: 9000,
        suggested: true,
      },
    ],
  },
};

describe("a group's panel and a selection", () => {
  const openRefunds = (extra = {}) => {
    explained.data = refunds;
    const shown = view(extra);
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    return {
      shown,
      panel: screen.getByRole("complementary", { name: "Cluster details" }),
    };
  };

  it("explains a group: words, values, members, neighbours and links", () => {
    const onLens = vi.fn();
    const { panel } = openRefunds({ onLens });
    expect(explained.asked.at(-1)).toMatchObject({
      lens: "want",
      target: { cluster_id: "Refunds" },
      week: "this",
    });
    // Two phrases set it apart, each with its shares in a tooltip.
    expect(within(panel).getByText("Sets it apart")).toBeInTheDocument();
    expect(within(panel).getByText("send the refund")).toBeInTheDocument();
    expect(within(panel).queryByText("third phrase")).toBeNull();
    // A value that fails more: here against the whole map, and how often.
    expect(within(panel).getByText("What stands out")).toBeInTheDocument();
    expect(within(panel).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(panel).toHaveTextContent("Fails 3.2× · 40% vs 13%");
    // The failing part the map found, with Explain and Select it.
    expect(within(panel).getByText("Failing part")).toBeInTheDocument();
    expect(within(panel).getByText("Prompt v2.4 part")).toBeInTheDocument();
    expect(
      within(panel).getByRole("button", { name: "Explain" }),
    ).toBeVisible();
    // Typical members and edge cases, each edge case with its reason.
    expect(panel).toHaveTextContent("Asked when the refund arrives");
    expect(panel).toHaveTextContent("Sits nearer Promo code");
    // The nearest group, a word common there and how they differ.
    expect(within(panel).getByText("Nearest groups")).toBeInTheDocument();
    expect(within(panel).getByText("coupon")).toBeInTheDocument();
    expect(panel).toHaveTextContent("33% vs 30%");
    // What the AI did in these sessions switches grouping.
    fireEvent.click(
      within(panel).getByRole("button", { name: /Looked up and answered/ }),
    );
    expect(onLens).toHaveBeenCalledWith("did");
  });

  it("opens a nearest group's panel from the row", () => {
    const { panel } = openRefunds();
    fireEvent.click(within(panel).getByRole("button", { name: /coupon/ }));
    expect(
      screen.getByRole("complementary", { name: "Cluster details" }),
    ).toHaveTextContent("Promo code");
  });

  it("reads a failing part and selects its dots", () => {
    const { panel } = openRefunds();
    fireEvent.click(within(panel).getByRole("button", { name: "Explain" }));
    expect(explained.asked.at(-1).target).toEqual({ lobe_id: "Refunds:fail" });
    // The part's panel offers Select it under ⋯.
    const part = screen.getByRole("complementary", { name: "Cluster details" });
    expect(part).toHaveTextContent("Prompt v2.4 part");
    const more = within(part).getByRole("button", { name: "More actions" });
    fireEvent.click(more);
    fireEvent.click(screen.getByRole("menuitem", { name: "Select it" }));
    // The six dots of the part: the bar and the selection's panel. QA: the
    // bar read the dots' weights (6 × 90 = 540) one click from a box that
    // said 300; a part picked whole reads its counted size.
    const bar = screen.getByRole("toolbar", { name: "Selection" });
    expect(bar).toHaveTextContent("300 sessions · 33% failed");
    expect(bar).not.toHaveTextContent("540");
    expect(
      screen.getByRole("complementary", { name: "Cluster details" }),
    ).toHaveTextContent("Selection");
    expect(explained.asked.at(-1).target.unit_ids).toHaveLength(6);
    // Esc clears the selection.
    const map = screen.getByRole("group", { name: "Conversation map" });
    fireEvent.keyDown(map, { key: "Escape" });
    expect(screen.queryByRole("toolbar", { name: "Selection" })).toBeNull();
  });

  // QA: Refund's part read "since Dec 14", the name of the map's day that
  // holds the evening of Dec 13, where its first units started.
  it("dates a failing part by its first unit's own date", () => {
    explained.data = refunds;
    const dated = semanticCloud(
      {
        ...payload,
        clusters: payload.clusters.map((c) =>
          c.id === "Refunds"
            ? {
                ...c,
                lobes: c.lobes.map((l) => ({
                  ...l,
                  since_day: 8,
                  since_date: "2026-12-08",
                })),
              }
            : c,
        ),
      },
      7,
    );
    view({ model: dated, shown: dated.groups.map((g) => g.topic) });
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    const panel = screen.getByRole("complementary", {
      name: "Cluster details",
    });
    expect(panel).toHaveTextContent("since Dec 8");
    expect(panel).not.toHaveTextContent("since Dec 9");
  });

  it("names only a value more common in the selection on its bar", () => {
    const rarer = { ...refunds.stands_out[0], share: 0, kind: "fails" };
    const { panel } = openRefunds();
    explained.data = { ...refunds, stands_out: [rarer] };
    fireEvent.click(within(panel).getByRole("button", { name: "Select it" }));
    const bar = screen.getByRole("toolbar", { name: "Selection" });
    expect(bar).not.toHaveTextContent("Prompt v2.4");
    explained.data = refunds;
  });

  // SPEC-v9-map §8: "312 sessions · mostly Refund status · 71% failed",
  // with the standout chip in its short words ("Prompt v2.4", not
  // "Prompt version v2.4").
  it("says which group a selection mostly sits in, and names the value short", () => {
    const { panel } = openRefunds();
    explained.data = {
      ...refunds,
      kind: "selection",
      stands_out: [{ ...refunds.stands_out[0], v_label: "v2.4" }],
      clusters: [{ cluster_id: "Refunds", name: "Refunds", share: 0.9 }],
    };
    fireEvent.click(within(panel).getByRole("button", { name: "Select it" }));
    const bar = screen.getByRole("toolbar", { name: "Selection" });
    expect(within(bar).getByRole("status")).toHaveTextContent(
      /sessions · mostly Refunds · \d+% failed$/,
    );
    expect(bar).toHaveTextContent("Prompt v2.4 ·");
    expect(bar).not.toHaveTextContent("Prompt version v2.4");
    explained.data = refunds;
  });

  // QA (coding): the chip read "Service version Agent 1.8 · …" and a long
  // "mostly …" group squeezed it to "Service v…".
  it("names a version value by itself and lets a long group name give way", () => {
    const { panel } = openRefunds();
    explained.data = {
      ...refunds,
      kind: "selection",
      stands_out: [
        {
          ...refunds.stands_out[0],
          key: "service_version",
          label: "Service version",
          v: "Agent 1.8",
          v_label: "Agent 1.8",
        },
      ],
      clusters: [{ cluster_id: "Refunds", name: "Refunds", share: 0.9 }],
    };
    fireEvent.click(within(panel).getByRole("button", { name: "Select it" }));
    const bar = screen.getByRole("toolbar", { name: "Selection" });
    expect(bar).toHaveTextContent("Agent 1.8 ·");
    expect(bar).not.toHaveTextContent("Service version");
    expect(within(bar).getByTestId("selection-where")).toHaveStyle({
      textOverflow: "ellipsis",
    });
    explained.data = refunds;
  });

  it("offers Open topic, Why different? and the ⋯ actions", () => {
    const onWhy = vi.fn();
    const onNavigate = vi.fn();
    // The Topics list says the explainer can answer: a saved explanation.
    const why = { clickable: true, explanation_id: "x1" };
    const readings = new Map([["Refunds", { why }]]);
    const { panel } = openRefunds({ onWhy, onNavigate, readings });
    expect(
      within(panel).getByRole("button", { name: "Open topic" }),
    ).toBeVisible();
    fireEvent.click(
      within(panel).getByRole("button", { name: "Why different?" }),
    );
    // The saved explanation goes with it, so the page opens it.
    expect(onWhy).toHaveBeenCalledWith(
      expect.objectContaining({ id: "Refunds", why }),
    );
    fireEvent.click(
      within(panel).getByRole("button", { name: "More actions" }),
    );
    const menu = screen.getByRole("menu", { name: "More actions" });
    const items = within(menu)
      .getAllByRole("menuitem")
      .map((item) => item.textContent);
    expect(items).toEqual([
      "Rename",
      "Split",
      "Merge into",
      "Ask about these",
      "Explain in Insights",
      "Open in Sessions",
    ]);
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: "Explain in Insights" }),
    );
    expect(onNavigate).toHaveBeenCalledWith(
      expect.stringContaining("/insights/"),
    );
    expect(onNavigate.mock.calls[0][0]).toContain("/reports?new=1");
  });

  it("leads with the topic's measure and hides Why when it can't answer", () => {
    const readings = new Map([
      [
        "Refunds",
        {
          reading: { value: 0.61, previous: 0.92, delta: -0.31 },
          measure: {
            id: "resolution_rate",
            label: "Resolution rate",
            unit: "pct",
            higher_is_better: true,
          },
          comparison: "Previous 7 days",
          why: { clickable: false },
        },
      ],
    ]);
    const { panel } = openRefunds({ readings, onWhy: vi.fn() });
    expect(panel).toHaveTextContent("· Resolution rate 61%");
    expect(panel).toHaveTextContent("↓ 31");
    expect(
      within(panel).queryByRole("button", { name: "Why different?" }),
    ).toBeNull();
  });

  // The Topics table draws such a change grey, and its Why page says that it is
  // not a real one.
  it("leaves a change within the usual ups and downs grey", () => {
    const readingOf = (reading) =>
      new Map([
        [
          "Refunds",
          {
            reading,
            measure: {
              id: "resolution_rate",
              label: "Resolution rate",
              unit: "pct",
              higher_is_better: true,
            },
            comparison: "Previous 7 days",
          },
        ],
      ]);
    const fell = { value: 0.14, previous: 0.28, delta: -0.14 };
    const { panel, shown } = openRefunds({
      readings: readingOf({ ...fell, q: 0.4, significant: false }),
    });
    expect(within(panel).queryByText("↓ 14")).toBeNull();
    const quiet = within(panel).getByText("−14 pp");
    expect(quiet).toHaveStyle({ color: theme.palette.text.secondary });
    expect(quiet).toHaveAttribute("title", "Within the usual ups and downs");
    shown.unmount();
    // One that is real, but too small to call out.
    const small = openRefunds({
      readings: readingOf({
        value: 0.61,
        previous: 0.64,
        delta: -0.03,
        significant: true,
      }),
    });
    expect(within(small.panel).getByText("−3 pp")).toHaveStyle({
      color: theme.palette.text.secondary,
    });
    small.shown.unmount();
    const real = openRefunds({
      readings: readingOf({ ...fell, significant: true }),
    });
    expect(within(real.panel).getByText("↓ 14")).toHaveStyle({
      color: theme.palette.error.main,
    });
  });

  it("colours a group's own growth only where it grew against all", () => {
    const failing = (flags) => {
      const model = semanticCloud(
        {
          ...payload,
          meta: { ...payload.meta, all_change: "all sessions +62%" },
          clusters: payload.clusters.map((c) =>
            c.id === "Refunds"
              ? {
                  ...c,
                  size: 165,
                  prev_size: 100,
                  outcome_mix: { resolved: 40, unresolved: 125 },
                  flags,
                }
              : c,
          ),
        },
        7,
      );
      const shown = view({ model, shown: model.groups.map((g) => g.topic) });
      fireEvent.click(
        screen.getByRole("button", { name: /^Refunds, 165 sessions/ }),
      );
      const said = screen.getByText(/\+65% vs last week, all sessions \+62%/);
      return { said, shown };
    };
    const along = failing({ grew: false });
    expect(along.said).toHaveStyle({ color: theme.palette.text.secondary });
    along.shown.unmount();
    expect(failing({ grew: true }).said).toHaveStyle({
      color: theme.palette.error.main,
    });
  });

  it("hides Why different? on a topic the list sent no answer for", () => {
    // A topic that did not move: the Topics list looks up no explanation.
    const { panel } = openRefunds({ onWhy: vi.fn() });
    expect(
      within(panel).queryByRole("button", { name: "Why different?" }),
    ).toBeNull();
  });

  it("renames a topic from its panel, with Undo", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({ undo: { op: "undo", edit_id: "e1" } });
    enqueueSnackbar.mockClear();
    const { panel } = openRefunds();
    fireEvent.click(
      within(panel).getByRole("button", { name: "More actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const popup = screen.getByRole("dialog", { name: "Rename group" });
    fireEvent.change(within(popup).getByLabelText("Topic name"), {
      target: { value: "Refund status" },
    });
    fireEvent.click(within(popup).getByRole("button", { name: "Save" }));
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({
          op: "rename",
          topic_ids: ["Refunds"],
          name: "Refund status",
        }),
      ),
    );
    await vi.waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Renamed to “Refund status”. Past and new sessions show the new name.",
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });

  it("merges a topic into a suggested group from a searchable menu", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({});
    const { panel } = openRefunds();
    fireEvent.click(
      within(panel).getByRole("button", { name: "More actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Merge into" }));
    const menu = screen.getByRole("menu", { name: "Merge into" });
    expect(within(menu).getByText("Suggested")).toBeInTheDocument();
    expect(within(menu).getByLabelText("Find a group")).toBeInTheDocument();
    fireEvent.click(within(menu).getAllByRole("menuitem")[0]);
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({
          op: "merge",
          topic_ids: ["Refunds"],
          into: "Promo code",
        }),
      ),
    );
    // Merged away, the group reads as its target while the merge is
    // pending: its panel closes and its own label leaves the map.
    await vi.waitFor(() =>
      expect(
        screen.queryByRole("complementary", { name: "Cluster details" }),
      ).toBeNull(),
    );
    expect(
      screen.queryByRole("button", { name: "Refunds, 12,480 sessions" }),
    ).toBeNull();
  });

  it("names a selection as a new topic seeded by its units", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({ topic_ids: ["t-new"] });
    enqueueSnackbar.mockClear();
    explained.data = { ...refunds, kind: "selection", suggested_name: "Late" };
    view();
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select it" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Name as a new topic" }),
    );
    const popup = screen.getByRole("dialog", { name: "Name as a new topic" });
    expect(within(popup).getByLabelText("Topic name")).toHaveValue("Late");
    fireEvent.click(within(popup).getByRole("button", { name: "Create" }));
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({ op: "add", name: "Late", lens: "want" }),
      ),
    );
    expect(edits.post.mock.calls[0][0].unit_ids).toHaveLength(6);
    // Each dot stands for 90 sessions: as a split's parts, the toast says
    // only the dots' own six seeded it.
    await vi.waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Added “Late” to What users want · sorting 30 days · seeded with 6 of its about 540 sessions, one for each dot",
        expect.anything(),
      ),
    );
    // QA: the new topic showed on the map only after its next read, 3-5 s
    // on: it is drawn on its dots at once, sorting.
    const sorting = await screen.findAllByText(/Late · Sorting/);
    expect(sorting.length).toBeGreaterThan(0);
  });

  it("adds selected dots to a topic and says how many units moved", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({ undo: { op: "undo", edit_id: "e3" } });
    enqueueSnackbar.mockClear();
    explained.data = { ...refunds, kind: "selection" };
    view();
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select it" }));
    fireEvent.click(
      screen.getByRole("button", { name: "More selection actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Add to topic" }));
    const menu = screen.getByRole("menu", { name: "Add to topic" });
    fireEvent.click(within(menu).getByRole("menuitem", { name: /Promo code/ }));
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({ op: "move_session", into: "Promo code" }),
      ),
    );
    // Six dots of 90 sessions each: six units moved, and the message says
    // what the dots stand for.
    await vi.waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Moved 6 sessions (one for each dot; the dots stand for about 540) to “Promo code”. Their dots move on the map in about 10 minutes.",
        expect.anything(),
      ),
    );
  });

  it("moves every unit the selected dots stand for when no filters are on", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({
      undo: { op: "undo", edit_id: "e3" },
      moved: 540,
    });
    enqueueSnackbar.mockClear();
    explained.data = { ...refunds, kind: "selection" };
    view({ range: { end: "2026-12-14T00:00:00Z", filters: [] } });
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select it" }));
    fireEvent.click(
      screen.getByRole("button", { name: "More selection actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Add to topic" }));
    const menu = screen.getByRole("menu", { name: "Add to topic" });
    fireEvent.click(within(menu).getByRole("menuitem", { name: /Promo code/ }));
    // The map's window end goes with the dots: the server finds every unit
    // each dot stands for on that map.
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({
          op: "move_session",
          into: "Promo code",
          map_end: "2026-12-14T00:00:00Z",
        }),
      ),
    );
    await vi.waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Moved 540 sessions to “Promo code”. Their dots move on the map in about 10 minutes.",
        expect.anything(),
      ),
    );
  });

  it("moves only the dots' own units while filters narrow the map", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({ undo: { op: "undo", edit_id: "e3" } });
    explained.data = { ...refunds, kind: "selection" };
    view({ range: { end: "2026-12-14T00:00:00Z", filters: [{ id: "f" }] } });
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select it" }));
    fireEvent.click(
      screen.getByRole("button", { name: "More selection actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Add to topic" }));
    const menu = screen.getByRole("menu", { name: "Add to topic" });
    fireEvent.click(within(menu).getByRole("menuitem", { name: /Promo code/ }));
    await vi.waitFor(() => expect(edits.post).toHaveBeenCalled());
    expect(edits.post.mock.calls[0][0]).not.toHaveProperty("map_end");
  });

  it("splits the failing part off as a topic and selects its dots", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({ undo: { op: "undo", edit_id: "e2" } });
    enqueueSnackbar.mockClear();
    const { panel } = openRefunds();
    fireEvent.click(
      within(panel).getByRole("button", { name: "More actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Split" }));
    const menu = screen.getByRole("menu", { name: "Make its own topic" });
    expect(within(menu).getAllByRole("menuitem")).toHaveLength(2);
    fireEvent.click(within(menu).getAllByRole("menuitem")[0]);
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({
          op: "add",
          name: "Refunds: prompt v2.4 part",
          unit_ids: ["Refunds-0"],
        }),
      ),
    );
    await vi.waitFor(() =>
      expect(screen.getByRole("toolbar", { name: "Selection" })).toBeVisible(),
    );
    // The part's one dot stands for 300 sessions: the message says it was
    // seeded with that dot's own session.
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Split “Refunds” into 2 topics in What users want · seeded with 1 of its about 300 sessions, one for each dot. They fill in as sessions are re-sorted.",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("moves selected units into a topic from Add to topic", async () => {
    edits.post.mockReset();
    edits.post.mockResolvedValue({ undo: { op: "undo", edit_id: "e3" } });
    explained.data = null;
    view();
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select it" }));
    fireEvent.click(
      screen.getByRole("button", { name: "More selection actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Add to topic" }));
    const menu = screen.getByRole("menu", { name: "Add to topic" });
    const promo = within(menu).getByRole("menuitem", { name: /Promo code/ });
    fireEvent.click(promo);
    await vi.waitFor(() =>
      expect(edits.post).toHaveBeenCalledWith(
        expect.objectContaining({ op: "move_session", into: "Promo code" }),
      ),
    );
    expect(edits.post.mock.calls[0][0].unit_ids).toHaveLength(6);
  });

  it("opens a group's few dots by id when its topic can't be a list filter", () => {
    // These fixture topics are named, not ids, so no "Topic is" filter
    // can carry them (useMapHandoffs.test.jsx covers a topic's own link).
    edits.units.mockReset();
    const onNavigate = vi.fn();
    const { panel } = openRefunds({ onNavigate });
    fireEvent.click(
      within(panel).getByRole("button", { name: "More actions" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Open in Sessions" }));
    expect(edits.units).not.toHaveBeenCalled();
    expect(onNavigate.mock.calls[0][0]).toContain("observeLinkFilter");
  });

  it("opens a topic's list on the week drawn, not the two weeks read", () => {
    const topic_id = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";
    const clusters = payload.clusters.map((c) =>
      c.id === "Refunds" ? { ...c, topic_id } : c,
    );
    const listed = semanticCloud({ ...payload, clusters }, 7);
    const datesOf = (move) => {
      const onNavigate = vi.fn();
      const { panel, shown } = openRefunds({
        model: listed,
        shown: listed.groups.map((g) => g.topic),
        range: {
          start: "2026-12-01T00:00:00.000Z",
          end: "2026-12-15T00:00:00.000Z",
          filters: [],
        },
        onNavigate,
      });
      if (move)
        fireEvent.keyDown(screen.getByRole("slider", { name: "Week shown" }), {
          key: move,
        });
      fireEvent.click(
        within(panel).getByRole("button", { name: "More actions" }),
      );
      fireEvent.click(
        screen.getByRole("menuitem", { name: "Open in Sessions" }),
      );
      const url = new URL(onNavigate.mock.calls[0][0], "https://x.invalid");
      shown.unmount();
      expect(url.searchParams.get("topic")).toBe(`want:${topic_id}`);
      const dates = JSON.parse(url.searchParams.get("sessionDateFilter"));
      return dates.dateFilter.map((at) => new Date(at).toISOString());
    };
    expect(datesOf()).toEqual([
      "2026-12-08T00:00:00.000Z",
      "2026-12-15T00:00:00.000Z",
    ]);
    // The week moved a day back.
    expect(datesOf("ArrowLeft")).toEqual([
      "2026-12-07T00:00:00.000Z",
      "2026-12-14T00:00:00.000Z",
    ]);
  });

  it("asks about a selection, scoped to the units handed over", () => {
    const onNavigate = vi.fn();
    explained.data = null;
    view({ onNavigate });
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Select it" }));
    const bar = screen.getByRole("toolbar", { name: "Selection" });
    fireEvent.click(
      within(bar).getByRole("button", { name: "Ask about these" }),
    );
    expect(onNavigate.mock.calls[0][0]).toContain("/ask?new=1");
  });
});

describe("the map's days", () => {
  it("draws the last week on a 14-day track and moves it a day", () => {
    view();
    const track = screen.getByRole("slider", { name: "Week shown" });
    expect(track).toHaveAttribute("aria-valuetext", "Dec 8 – Dec 14");
    fireEvent.keyDown(track, { key: "ArrowLeft" });
    expect(track).toHaveAttribute("aria-valuetext", "Dec 7 – Dec 13");
    // Off the default week, the day it ends on shows in bold.
    expect(screen.getByText("Dec 13")).toBeInTheDocument();
  });

  it("plays the 14 days a day at a time from the first week", () => {
    vi.useFakeTimers();
    view();
    fireEvent.click(screen.getByRole("button", { name: "Play the 14 days" }));
    const track = screen.getByRole("slider", { name: "Week shown" });
    expect(track).toHaveAttribute("aria-valuenow", "0");
    act(() => {
      vi.advanceTimersByTime(700);
    });
    expect(track).toHaveAttribute("aria-valuenow", "1");
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    act(() => {
      vi.advanceTimersByTime(1400);
    });
    expect(track).toHaveAttribute("aria-valuenow", "1");
    vi.useRealTimers();
  });

  it("shows the day Play has reached large over the map", () => {
    // Dots on every day, so the first week Play draws has some.
    const points = payload.points.map((p, i) => ({ ...p, day: i % 14 }));
    const spread = semanticCloud({ ...payload, points }, 7);
    view({ model: spread, shown: spread.groups.map((g) => g.topic) });
    fireEvent.click(screen.getByRole("button", { name: "Play the 14 days" }));
    // Play starts on the first week, which ends on Dec 7.
    const said = screen.getAllByRole("status").map((s) => s.textContent);
    expect(said).toContain("Dec 7");
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
  });

  it("compares with last week: rings, a Before row and what grew", () => {
    const [refunds, ...rest] = payload.clusters;
    const grown = { ...refunds, flags: { grew: true } };
    view({
      model: semanticCloud({ ...payload, clusters: [grown, ...rest] }, 7),
    });
    fireEvent.click(screen.getByLabelText("Compare"));
    expect(screen.getByText("Before")).toBeInTheDocument();
    // Refunds: 12,480 this week against 50 last week, more than the rest.
    expect(
      screen.getByRole("button", {
        name: "Refunds, 12,480 sessions, Grew +24860%",
      }),
    ).toBeInTheDocument();
  });

  it("compares with the week before a release the hub compares to", () => {
    const meta = {
      ...payload.meta,
      releases: [{ id: "r1", name: "Prompt v2.4", at: "", day: 9 }],
    };
    const released = semanticCloud({ ...payload, meta }, 7);
    view({
      model: released,
      shown: released.groups.map((g) => g.topic),
      baseline: "release:r1",
    });
    // The switch keeps its one word (map.js:2281); its tip names the week.
    fireEvent.click(screen.getByLabelText("Compare"));
    expect(screen.getByText("Before")).toBeInTheDocument();
    expect(screen.queryByLabelText("Before Prompt v2.4")).toBeNull();
    // The ghost bracket spans the days the rings draw: the seven before
    // the release (days 2-8), never past its mark.
    expect(document.querySelector("[data-ghost]")).toHaveAttribute(
      "data-ghost",
      "2-9",
    );
  });

  // The hub's Compare is off the map's toolbar: the map's own offers the
  // releases in its days, and sets the hub's Compare with the switch on.
  it("picks the week before a release from the map's own Compare", () => {
    const meta = {
      ...payload.meta,
      releases: [{ id: "r1", name: "Prompt v2.4", at: "", day: 9 }],
    };
    const released = semanticCloud({ ...payload, meta }, 7);
    const onBaseline = vi.fn();
    view({
      model: released,
      shown: released.groups.map((g) => g.topic),
      onBaseline,
    });
    // The design's row has the Compare switch alone: what it compares with
    // shows once it is on.
    expect(
      screen.queryByRole("button", { name: "Compare with: Last week" }),
    ).toBeNull();
    fireEvent.click(screen.getByLabelText("Compare"));
    fireEvent.click(
      screen.getByRole("button", { name: "Compare with: Last week" }),
    );
    const menu = screen.getByRole("menu", { name: "Compare with" });
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: /Before Prompt v2.4/ }),
    );
    expect(onBaseline).toHaveBeenCalledWith("release:r1");
    expect(screen.getByRole("checkbox", { name: "Compare" })).toBeChecked();
  });

  it("fades the dots the hub's filters leave out, where they sit", () => {
    const filtered = semanticCloud(
      {
        ...payload,
        // Every Promo code dot and half the rest are left out.
        points: payload.points.map((p, i) =>
          p.cluster_id === "Promo code" || i % 2 ? { ...p, matches: false } : p,
        ),
      },
      7,
    );
    const { container } = render(
      <ThemeProvider theme={theme}>
        <MapView
          model={filtered}
          shown={filtered.groups.map((g) => g.topic)}
          onOpenTopic={vi.fn()}
        />
      </ThemeProvider>,
    );
    expect(filtered.faded.get("Promo code")).toHaveLength(10);
    // Promo code keeps its place, faded, and its label, dimmed: the labels
    // do not change with the filters (the design dims low-match labels).
    expect(filtered.groups.map((g) => g.topic.id)).toContain("Promo code");
    const promo = screen.getByRole("button", { name: /^Promo code/ });
    expect(promo).toHaveStyle({ opacity: "0.4" });
    expect(container.querySelector('path[opacity="0.12"]')).not.toBeNull();
  });

  it("gives a topic page's map a range pill in place of the track", () => {
    view({ size: "topic", topicId: "Refunds" });
    expect(screen.queryByRole("slider", { name: "Week shown" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Dec 8 – Dec 14" }));
    const menu = screen.getByRole("menu", { name: "Days shown" });
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.firstChild.textContent),
    ).toEqual(["This week", "Last week", "Last 14 days"]);
  });

  // QA: with Last 14 days the header kept the week's 12,480 while the
  // neighbours counted 14 days. It counts the topic's dots in the days
  // shown, as they do.
  it("counts a topic page's topic for the days its pill shows", () => {
    view({ size: "topic", topicId: "Refunds" });
    expect(screen.getByText(/^12,480 sessions · 1 dot ≈ 90$/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Dec 8 – Dec 14" }));
    const menu = screen.getByRole("menu", { name: "Days shown" });
    fireEvent.click(within(menu).getByText("Last 14 days"));
    // Its twelve dots of 90 sessions each, in the 14 days.
    expect(screen.getByText(/^1,080 sessions · 1 dot ≈ 90$/)).toBeVisible();
  });

  // map.js:2291: the header counts every dot of the topic in the days
  // shown, those the hub's filters fade too, not only the matching ones.
  it("counts a topic page's faded dots too under a filter", () => {
    const filtered = semanticCloud(
      {
        ...payload,
        points: payload.points.map((p, i) =>
          i % 2 ? { ...p, matches: false } : p,
        ),
      },
      7,
    );
    view({
      size: "topic",
      topicId: "Refunds",
      model: filtered,
      shown: filtered.groups.map((g) => g.topic),
    });
    fireEvent.click(screen.getByRole("button", { name: "Dec 8 – Dec 14" }));
    const menu = screen.getByRole("menu", { name: "Days shown" });
    fireEvent.click(within(menu).getByText("Last 14 days"));
    expect(screen.getByText(/^1,080 sessions · 1 dot ≈ 90$/)).toBeVisible();
  });
});

describe("a map label", () => {
  // QA voice: "Medical records request, 1 calls". A count of one takes
  // the project's singular word.
  it("counts one in the singular unit and more in the plural", () => {
    const label = (count) => ({
      key: `m${count}`,
      kind: "group",
      name: `Medical records request ${count}`,
      count,
      group: { topic: { id: `m${count}`, flags: {} } },
      left: 0,
      top: 0,
    });
    render(
      <ThemeProvider theme={theme}>
        {[1, 2].map((count) => (
          <MapLabel
            key={count}
            label={label(count)}
            unit="calls"
            unitOne="call"
            onClick={vi.fn()}
            onHover={vi.fn()}
          />
        ))}
      </ThemeProvider>,
    );
    expect(
      screen.getByRole("button", { name: "Medical records request 1, 1 call" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "Medical records request 2, 2 calls",
      }),
    ).toBeInTheDocument();
  });

  // More people asking is no fault, whatever way the group moved.
  it("writes a group's growth in grey", () => {
    const label = (text, up) => ({
      key: text,
      kind: "group",
      name: "Refunds",
      count: 79,
      badge: { text, up },
      group: { topic: { id: text, flags: {} } },
      left: 0,
      top: 0,
    });
    render(
      <ThemeProvider theme={theme}>
        <MapLabel
          label={label("Grew +119%", true)}
          unit="sessions"
          onClick={vi.fn()}
          onHover={vi.fn()}
        />
      </ThemeProvider>,
    );
    expect(screen.getByText("Grew +119%")).toHaveStyle({
      color: theme.palette.text.secondary,
    });
  });
});

describe("a conversation opened from the map", () => {
  let go;
  let place;
  function Where() {
    go = useNavigate();
    place = useLocation().pathname;
    return null;
  }
  const open = () => {
    explained.data = refunds;
    projects += 1;
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/before", "/map"]} initialIndex={1}>
            <Where />
            <Routes>
              <Route path="/before" element={null} />
              <Route
                path="/map"
                element={
                  <MapView
                    model={model}
                    shown={model.groups.map((g) => g.topic)}
                    projectId={`p${projects}`}
                    onOpenTopic={vi.fn()}
                  />
                }
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Refunds, 12,480 sessions" }),
    );
  };
  const sentence = () =>
    screen.getByRole("button", { name: /Asked when the refund arrives/ });
  const dialog = () => screen.queryByRole("dialog", { name: "Conversation" });
  // The screen holds the focus while it is there.
  const close = () => {
    const button = within(dialog()).getByRole("button");
    button.focus();
    fireEvent.click(button);
    expect(dialog()).toBeNull();
  };

  it("gives the focus back to the sentence it was opened from", async () => {
    open();
    sentence().focus();
    fireEvent.click(sentence());
    close();
    await waitFor(() => expect(sentence()).toHaveFocus());
  });

  it("gives it back to the map for a dot, and where the sentence is gone", async () => {
    open();
    const map = screen.getByRole("group", { name: "Conversation map" });
    // Pressed on the map, the map has the focus.
    map.focus();
    fireEvent.click(sentence());
    close();
    await waitFor(() => expect(map).toHaveFocus());
    sentence().focus();
    fireEvent.click(sentence());
    fireEvent.click(screen.getByRole("button", { name: "Close cluster" }));
    close();
    await waitFor(() => expect(map).toHaveFocus());
  });

  // On a phone the screen covers the map, and Back is how one closes it.
  it("closes with Back and stays on the map, and leaves no step behind on closing", () => {
    const back = (steps) => act(() => go(steps));
    open();
    fireEvent.click(sentence());
    expect(dialog()).not.toBeNull();
    back(-1);
    expect(dialog()).toBeNull();
    expect(place).toBe("/map");
    // Forward opens it again, with the group's panel still there.
    back(1);
    expect(shown.screen.mock.calls.at(-1)[0].rowData.session_id).toBe(
      "Refunds-1",
    );
    expect(sentence()).toBeVisible();
    // Another one takes its place: one Back closes that one too.
    fireEvent.click(
      screen.getByRole("button", { name: /Asked to change the address/ }),
    );
    expect(shown.screen.mock.calls.at(-1)[0].rowData.session_id).toBe(
      "Refunds-2",
    );
    back(-1);
    expect(dialog()).toBeNull();
    // Closed by its own button, the next Back leaves the map.
    fireEvent.click(sentence());
    close();
    back(-1);
    expect(place).toBe("/before");
  });

  it("stays open when the page behind changes its address", () => {
    open();
    fireEvent.click(sentence());
    act(() => go("/map?days=14"));
    expect(dialog()).not.toBeNull();
    // Closing goes nowhere then.
    close();
    expect(place).toBe("/map");
    act(() => go(-1));
    expect(dialog()).not.toBeNull();
  });
});

describe("a dot read over the map", () => {
  const point = model.groups[0].points[0];
  const reader = ({ known = null, ...extra } = {}) => {
    const client = new QueryClient();
    if (known) {
      const { queryKey } = readingQuery("p1", point.id, "want");
      client.setQueryData(queryKey, known);
    }
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MapTranscript
            projectId="p1"
            lens="want"
            point={point}
            group={model.groups[0]}
            meta={payload.meta}
            onClose={vi.fn()}
            {...extra}
          />
        </ThemeProvider>
      </QueryClientProvider>,
    );
    return shown.screen.mock.calls.at(-1)[0];
  };

  it("opens in the session screen, in one column, with no next one", () => {
    const props = reader();
    expect(props).toMatchObject({
      unit: "session",
      rowData: { session_id: point.id },
      width: "narrow",
      labels: payload.meta.outcome_labels,
      // Every dot of the map was read.
      awaitsReading: true,
      more: [],
    });
    // The dots have no order, and do not say where their conversation broke:
    // it opens at its beginning.
    expect(props.walk).toBeUndefined();
    expect(props.at).toBeUndefined();
    expect(props.topic.id).toBeUndefined();
  });

  it("offers the page of its topic, once that is known", () => {
    const topic = { id: "Refunds", name: "Refunds", lens: "want" };
    const onOpenTopic = vi.fn();
    const { more } = reader({ known: refund({ topic }), onOpenTopic });
    expect(more.map((one) => one.text)).toEqual(["Open Refunds"]);
    more[0].onClick();
    expect(onOpenTopic).toHaveBeenCalledWith(
      expect.objectContaining({ id: "Refunds" }),
      point.id,
    );
    // Not on that topic's own page.
    cleanup();
    expect(reader({ known: refund({ topic }) }).more).toEqual([]);
  });
});

describe("what the map says and how it is used", () => {
  const cloud = ({ meta = {}, clusters, points } = {}) =>
    semanticCloud(
      {
        ...payload,
        meta: { ...payload.meta, ...meta },
        clusters: clusters ?? payload.clusters,
        points: points ?? payload.points,
      },
      7,
    );
  const show = (made, extra = {}) =>
    view({ model: made, shown: made.groups.map((g) => g.topic), ...extra });
  const reading = (made = model, extra = {}) =>
    render(
      <MemoryRouter>
        <QueryClientProvider client={new QueryClient()}>
          <ThemeProvider theme={theme}>
            <MapView
              model={made}
              shown={made.groups.map((g) => g.topic)}
              projectId={`p${(projects += 1)}`}
              onOpenTopic={vi.fn()}
              {...extra}
            />
          </ThemeProvider>
        </QueryClientProvider>
      </MemoryRouter>,
    );
  const label = (name) => screen.getByRole("button", { name });
  const panel = () =>
    screen.queryByRole("complementary", { name: "Cluster details" });
  const colourBy = (name) => {
    fireEvent.click(screen.getByRole("button", { name: /^Colour by/ }));
    fireEvent.click(screen.getByRole("menuitem", { name }));
  };
  // Where the first group's dots are drawn.
  const spots = () => {
    const path = document.querySelector('g[data-kind="topic"] path');
    return [...path.getAttribute("d").matchAll(/M(-?[\d.]+),(-?[\d.]+)h/g)].map(
      ([, x, y]) => [Number(x), Number(y)],
    );
  };
  // Flights are cuts, so the camera is at once where it ends.
  const cuts = () => {
    vi.stubGlobal("matchMedia", (query) => ({
      matches: query.includes("reduce"),
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    onTestFinished(() => vi.unstubAllGlobals());
  };

  it("names the grey dots and the grey of the panel's bar", () => {
    const clusters = payload.clusters.map((c) =>
      c.id === "Promo code"
        ? {
            ...c,
            size: 100,
            outcome_mix: { resolved: 50, unresolved: 21, unclear: 29 },
          }
        : c,
    );
    const points = payload.points.map((p, i) =>
      i === 0 ? { ...p, outcome: "unclear" } : p,
    );
    show(cloud({ clusters, points }));
    colourBy("How it ended");
    const unclear = screen.getByRole("button", { name: "Unclear" });
    fireEvent.click(unclear);
    expect(unclear).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(label("Promo code, 100 sessions"));
    expect(within(panel()).getByText("Unclear 29%")).toBeVisible();
  });

  // Painted red for its quiet failures, a group's card said "5% failed".
  it("says how many failed quietly on a red group's card and panel", () => {
    const clusters = payload.clusters.map((c) =>
      c.id === "Promo code"
        ? {
            ...c,
            size: 100,
            region: "failed_quietly",
            outcome_mix: { resolved: 40, partial: 55, unresolved: 5 },
            quiet: 57,
          }
        : c,
    );
    show(cloud({ meta: { lens: "did" }, clusters }));
    fireEvent.mouseEnter(label("Promo code, 100 sessions"));
    expect(
      screen.getByText("100 sessions · 57% failed quietly · 5% failed"),
    ).toBeVisible();
    fireEvent.click(label("Promo code, 100 sessions"));
    expect(within(panel()).getByText("· 57% failed quietly")).toBeVisible();
  });

  it("names a topic page's subtopics by colour and shows one alone", () => {
    view({ size: "topic", topicId: "Refunds" });
    const late = screen.getByRole("button", { name: "Late refund" });
    fireEvent.click(late);
    expect(late).toHaveAttribute("aria-pressed", "true");
  });

  it("calls a suggestion without a name a new group, and can hide it", () => {
    const clusters = payload.clusters.map((c) =>
      c.id === "sug:1" ? { ...c, name: "method · cybercrime" } : c,
    );
    show(cloud({ clusters }));
    const suggestion = { name: "New group, 1,180 sessions" };
    fireEvent.click(screen.getByRole("button", suggestion));
    const about = screen.getByRole("complementary", {
      name: "Suggested group",
    });
    expect(about).toHaveTextContent("New group");
    expect(about).toHaveTextContent("Common words: method · cybercrime");
    fireEvent.click(label("More map options"));
    const shownItem = screen.getByRole("menuitemcheckbox", {
      name: "Show suggested",
    });
    expect(shownItem).toHaveAttribute("aria-checked", "true");
    fireEvent.click(shownItem);
    expect(screen.queryByRole("button", suggestion)).toBeNull();
    expect(screen.queryByText("Suggested")).toBeNull();
  });

  it("names each group in the hint of its row as the row does", () => {
    const clusters = payload.clusters.map((c) =>
      c.id === "sug:1" ? { ...c, name: "method · cybercrime" } : c,
    );
    show(cloud({ clusters }));
    fireEvent.click(label("More map options"));
    fireEvent.click(
      screen.getByRole("menuitemcheckbox", { name: /List groups/ }),
    );
    const list = screen.getByRole("listbox", { name: "Groups" });
    const hints = within(list)
      .getAllByRole("option")
      .map((option) => option.title);
    expect(hints[0]).toMatch(/^Refunds · 12,480 · /);
    expect(hints).toContainEqual(
      expect.stringMatching(/^New group · 1,180 · /),
    );
  });

  it("lets go of the map where a press on a name is released outside of it", async () => {
    // jsdom has no pointer events here, and tells an event of another kind no
    // place.
    vi.stubGlobal(
      "PointerEvent",
      class extends MouseEvent {
        constructor(type, init) {
          super(type, init);
          this.pointerId = init.pointerId;
          this.isPrimary = init.isPrimary;
        }
      },
    );
    // A pointer is told where it is, or to what took it with the press.
    let held = null;
    const proto = window.Element.prototype;
    const { setPointerCapture } = proto;
    proto.setPointerCapture = function hold() {
      held = this;
    };
    onTestFinished(() => {
      proto.setPointerCapture = setPointerCapture;
      vi.unstubAllGlobals();
    });
    const drawn = () =>
      act(() => new Promise((resolve) => requestAnimationFrame(resolve)));
    show(model);
    const name = label("Promo code, 9,000 sessions");
    const pointer = { pointerId: 1, isPrimary: true, button: 0 };
    fireEvent.pointerDown(name, { ...pointer, clientX: 20, clientY: 20 });
    // One quick move takes it out of the map, where it is let go.
    const out = { ...pointer, clientX: 900, clientY: 20 };
    fireEvent.pointerMove(held ?? document.body, { ...out, buttons: 1 });
    fireEvent.pointerUp(held ?? document.body, out);
    held = null;
    await drawn();
    const before = spots();
    const back = { ...pointer, buttons: 0, clientX: 300, clientY: 200 };
    fireEvent.pointerMove(
      document.querySelector("svg:has(g[data-kind])"),
      back,
    );
    await drawn();
    expect(spots()).toEqual(before);
  });

  it("leaves out what a dot stands for where it is one session", () => {
    const one = cloud({
      meta: { sessions_per_point: 1, total: 685 },
      points: payload.points.map((p) => ({ ...p, sessions: 1 })),
    });
    show(one);
    expect(screen.getByText("685 sessions")).toBeVisible();
    expect(document.body).not.toHaveTextContent("≈");
    fireEvent.click(label("How this map is made"));
    const how = screen.getByRole("dialog", { name: "How this map is made" });
    expect(how).toHaveTextContent("Each dot is about one session.");
    expect(how).not.toHaveTextContent("Small groups");
  });

  it("says of a dot what that dot stands for, its date never cut", () => {
    const card = (sessions) => {
      const point = { ...model.groups[0].points[0], sessions };
      const { unmount } = render(
        <ThemeProvider theme={theme}>
          <PointCard
            hover={{ point, group: model.groups[0], at: { x: 0, y: 0 } }}
            frame={{ width: 800, height: 400 }}
            meta={{ ...payload.meta, sessions_per_point: 1 }}
            color="#000000"
          />
        </ThemeProvider>,
      );
      // The group's name has a line of its own: only that one may be cut.
      expect(screen.getByText("Refunds")).toBeVisible();
      expect(screen.getByText("Failed · Dec 13")).toBeVisible();
      const text = document.body.textContent;
      unmount();
      return text;
    };
    expect(card(1.7)).toContain("This dot ≈ 2 sessions like this.");
    expect(card(1.2)).not.toContain("≈");
  });

  it("goes back to the view a group was opened from, unless it was moved", () => {
    cuts();
    show(model);
    const map = screen.getByRole("group", { name: "Conversation map" });
    const before = spots();
    fireEvent.click(label("Refunds, 12,480 sessions"));
    expect(spots()).not.toEqual(before);
    fireEvent.click(label("Close cluster"));
    expect(spots()).toEqual(before);
    // From one group to the next, and back to where it all began.
    fireEvent.keyDown(map, { key: "Tab" });
    fireEvent.keyDown(map, { key: "Tab" });
    fireEvent.keyDown(map, { key: "Escape" });
    expect(spots()).toEqual(before);
    // Somebody who moved the map stays where they went.
    fireEvent.click(label("Refunds, 12,480 sessions"));
    fireEvent.keyDown(map, { key: "+" });
    const moved = spots();
    fireEvent.click(label("Close cluster"));
    expect(spots()).toEqual(moved);
  });

  it("lets the page scroll over a small map, and zooms there with Ctrl", () => {
    const wheel = (extra) => {
      const map = screen.getByRole("group", { name: "Conversation map" });
      const event = new WheelEvent("wheel", {
        deltaY: 300,
        bubbles: true,
        cancelable: true,
        ...extra,
      });
      const before = spots();
      act(() => {
        map.dispatchEvent(event);
      });
      expect(spots().join() !== before.join()).toBe(event.defaultPrevented);
      return event.defaultPrevented;
    };
    view({ size: "topic", topicId: "Refunds" });
    expect(wheel()).toBe(false);
    expect(wheel({ ctrlKey: true })).toBe(true);
    const before = spots();
    fireEvent.click(label("Zoom in"));
    expect(spots()).not.toEqual(before);
    cleanup();
    // The full map is what the page is there for.
    view();
    expect(wheel()).toBe(true);
    expect(screen.queryByRole("button", { name: "Zoom in" })).toBeNull();
  });

  it("opens the dot under a name, and the name's group beside it", async () => {
    reading();
    const [[clientX, clientY]] = spots();
    const name = label("Promo code, 9,000 sessions");
    fireEvent.mouseEnter(name);
    fireEvent.mouseMove(name, { clientX, clientY });
    // The pointer is on a dot of Refunds, which the name lies over.
    fireEvent.click(name, { clientX, clientY, detail: 1 });
    await waitFor(() =>
      expect(screen.getByRole("dialog", { name: "Conversation" })).toBeTruthy(),
    );
    expect(panel()).toHaveTextContent("Refunds");
    expect(screen.getByTestId("marked-dot")).toBeInTheDocument();
  });

  it("marks the dot a panel's sentence is of, as a dot of its own colour", () => {
    explained.data = refunds;
    onTestFinished(() => {
      explained.data = null;
    });
    reading();
    fireEvent.click(label("Refunds, 12,480 sessions"));
    expect(screen.queryByTestId("marked-dot")).toBeNull();
    fireEvent.mouseEnter(
      screen.getByRole("button", { name: /Asked when the refund arrives/ }),
    );
    const rings = screen.getByTestId("marked-dot").querySelectorAll("circle");
    expect(rings).toHaveLength(3);
    const drawn = document.querySelector('g[data-kind="topic"] path');
    expect(rings[2].getAttribute("fill")).toBe(drawn.getAttribute("stroke"));
  });

  it("keeps clear of an open session where there is room for both", async () => {
    explained.data = refunds;
    const width = window.innerWidth;
    const box = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(() => ({
        left: 200,
        top: 0,
        right: 1400,
        bottom: 400,
        width: 1200,
        height: 400,
      }));
    onTestFinished(() => {
      explained.data = null;
      window.innerWidth = width;
      box.mockRestore();
    });
    const sentence = () =>
      screen.getByRole("button", { name: /Asked when the refund arrives/ });
    const open = (room) => {
      window.innerWidth = room;
      reading();
      fireEvent.click(label("Refunds, 12,480 sessions"));
      const aside = panel();
      expect(aside).toBeVisible();
      sentence().focus();
      fireEvent.click(sentence());
      return aside;
    };
    // 440 of the row's 1,200 pixels lie under it.
    const aside = open(1440);
    expect(aside).not.toBeVisible();
    expect(aside.parentElement).toHaveStyle({ paddingRight: "440px" });
    const leave = screen.getByRole("button", { name: "Close the screen" });
    leave.focus();
    fireEvent.click(leave);
    expect(aside).toBeVisible();
    // The panel is there again in time to take the focus back.
    await waitFor(() => expect(sentence()).toHaveFocus());
    cleanup();
    // Too little of the map would be left: it stays as it is.
    expect(open(1200)).toBeVisible();
  });
});
