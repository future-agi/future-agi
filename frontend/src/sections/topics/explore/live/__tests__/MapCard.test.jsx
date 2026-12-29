import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import MapCard, { AnswerLine } from "../MapCard";

const reads = vi.hoisted(() => ({ map: null, full: null, asked: [] }));
vi.mock("../liveApi", () => ({
  useLiveRead: (kind, params, enabled) => {
    reads.asked.push({ kind, params, enabled });
    // `full`, when set, answers the card-size read alone.
    return params?.max_points === 6000 && reads.full ? reads.full : reads.map;
  },
}));
vi.mock("../../api/reviewApi", () => ({
  useReviewDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTopicReview: () => ({ data: { items: [] } }),
}));
vi.mock("../mapExplainApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useMapExplain: () => ({ data: null, isLoading: false }),
}));

const theme = createTheme({ palette: palette("light"), typography });
const day = (i) => `2026-12-${String(i + 1).padStart(2, "0")}`;
const days = Array.from({ length: 14 }, (_, i) => day(i));
const dots = (clusterId, n, x) =>
  Array.from({ length: n }, (_, i) => ({
    id: `${clusterId}-${i}`,
    cluster_id: clusterId,
    x: x + (i % 4) * 0.2,
    y: (i % 3) * 0.2,
    z: 0,
    day: i % 2 ? 12 : 3,
    outcome: "resolved",
    summary: `${clusterId} ${i}`,
    sessions: 90,
  }));
const cluster = (id, extra = {}) => ({
  id,
  topic_id: id,
  name: id,
  kind: "topic",
  color_index: 2,
  size: 900,
  prev_size: 800,
  outcome_mix: { resolved: 600, partial: 0, escalated: 0, unresolved: 300 },
  flags: {},
  lobes: [],
  ...extra,
});
const payload = {
  layout_version: "v1",
  refreshed_at: "2026-12-14T02:00:00Z",
  meta: {
    state: "ok",
    lens: "want",
    lens_label: "What users want",
    days,
    sessions_per_point: 90,
    total: 1800,
    unit_label: { one: "session", many: "sessions" },
    answer: {
      text: "Refunds · 33% unresolved · 2 suggested",
      bad: "33% unresolved",
      cluster_id: "Refunds",
    },
    highlights: [],
  },
  clusters: [cluster("Refunds"), cluster("Promo code")],
  points: [...dots("Refunds", 8, -4), ...dots("Promo code", 8, 4)],
};

// In a router: Add to dashboard's toast opens Dashboards.
const card = (extra = {}) =>
  render(
    <MemoryRouter>
      <ThemeProvider theme={theme}>
        <MapCard
          projectId="p1"
          lens="plan"
          end="2026-12-15T00:00:00Z"
          onOpenFull={vi.fn()}
          onOpenTopic={vi.fn()}
          {...extra}
        />
      </ThemeProvider>
    </MemoryRouter>,
  );

// The card is on screen: the observer says so as soon as it watches.
class OnScreen {
  constructor(callback) {
    this.callback = callback;
  }

  observe() {
    this.callback([{ isIntersecting: true }]);
  }

  disconnect() {}
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  reads.full = null;
});

describe("the map's Explore card", () => {
  it("reads no map until it nears the screen", () => {
    reads.map = { data: undefined, isLoading: true, isError: false };
    card();
    expect(reads.asked.at(-1).enabled).toBe(false);
  });

  it("shows the map with its answer, how to read it and its dots", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = { data: payload, isLoading: false, isError: false };
    const onOpenFull = vi.fn();
    card({ onOpenFull });
    expect(
      screen.getByRole("heading", { name: "What do the clusters look like?" }),
    ).toBeInTheDocument();
    // Map of names the grouping drawn, before Colour by, as the design's
    // card does.
    expect(
      screen.getByRole("button", { name: "Map of: What users want" }),
    ).toBeVisible();
    expect(screen.getByText("● 33% unresolved")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Position = how similar conversations are. Axes have no units.",
      ),
    ).toBeInTheDocument();
    // This week's dots (half of them), each standing for 90 sessions.
    expect(
      screen.getByText("8 dots · each ≈ 90 sessions · refreshed nightly"),
    ).toBeInTheDocument();
    // The map itself, named by its answer for a screen reader.
    expect(
      screen.getByRole("group", { name: payload.meta.answer.text }),
    ).toBeInTheDocument();
    // The card leaves Compare to the full map, as the design's card does.
    expect(screen.queryByRole("checkbox", { name: /Compare/ })).toBeNull();
    // Its foot: Add to dashboard, then Open full view.
    expect(
      screen.getByRole("button", { name: "Add to dashboard" }),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Open full view" }));
    // A grouping the map can't draw reads What users want, and the full view
    // opens on it.
    expect(onOpenFull).toHaveBeenLastCalledWith("want");
    const asked = reads.asked.at(-1);
    expect(asked.kind).toBe("map");
    expect(asked.enabled).toBe(true);
    expect(asked.params).toMatchObject({ lens: "want", max_points: 6000 });
  });

  // With country = China the table counted 115 sessions while the card's
  // headline spoke of everybody.
  it("reads the page's filters and says how many sessions match them", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    const filters = [{ column_id: "country" }];
    const matching = { ...payload.meta, matched: 115 };
    reads.map = {
      data: { ...payload, meta: matching },
      isLoading: false,
      isError: false,
    };
    card({ filters });
    for (const { params } of reads.asked.slice(-2))
      expect(params.filters).toEqual(filters);
    expect(
      screen.getByText(
        "115 of 1,800 sessions match the filters · 7 days to Dec 14. The others are faded, and still counted in the number beside each name.",
      ),
    ).toBeVisible();
    // Its answer is every session's: not said over some of them.
    expect(screen.queryByText("● 33% unresolved")).toBeNull();
  });

  it("keeps its answer, and says so, where the map can't draw a filter", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    const note = "Filter on Plan isn't drawn on the map yet";
    reads.map = {
      data: { ...payload, meta: { ...payload.meta, filter_note: note } },
      isLoading: false,
      isError: false,
    };
    card({ filters: [{ column_id: "plan" }] });
    expect(screen.getByText("● 33% unresolved")).toBeVisible();
    expect(screen.getByText(note)).toBeVisible();
  });

  // The card said "29 sessions" on a page of 807.
  it("says how many showed no feeling, on How users feel", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    const caption = "778 of 807 sessions showed no feeling, not drawn";
    reads.map = {
      data: { ...payload, meta: { ...payload.meta, lens: "feel", caption } },
      isLoading: false,
      isError: false,
    };
    card({ lens: "feel" });
    expect(screen.getByText(caption)).toBeVisible();
    cleanup();
    // Another grouping's caption belongs to the full map.
    card({ lens: "want" });
    expect(screen.queryByText(caption)).toBeNull();
  });

  it("names its seven days where the page shows another period", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = { data: payload, isLoading: false, isError: false };
    card({ otherDays: true });
    expect(screen.getByText(/7 days to Dec 14/)).toBeVisible();
    cleanup();
    card({ otherDays: true, end: new Date().toISOString() });
    expect(screen.getByText(/last 7 days/)).toBeVisible();
    cleanup();
    card();
    expect(screen.queryByText(/7 days/)).toBeNull();
  });

  // QA: under load the small read's "1 dot ≈ 1,991" showed for a while
  // with no note. Until the card-size read lands, its foot says so.
  it("says it is a preview while the card-size read is on its way", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = { data: payload, isLoading: false, isError: false };
    reads.full = { data: undefined, isLoading: true, isError: false };
    card();
    expect(
      screen.getByText("Preview with fewer dots · the full map is loading"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/refreshed nightly/)).toBeNull();
    reads.full = null;
  });

  it("draws another grouping from Map of, and says when it has no map yet", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = { data: payload, isLoading: false, isError: false };
    card({ lens: "want" });
    fireEvent.click(
      screen.getByRole("button", { name: "Map of: What users want" }),
    );
    const menu = screen.getByRole("menu", { name: "Map of" });
    const items = within(menu).getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "What users wantEvery session, grouped by what the user came to do",
      "Where AI falls shortOnly sessions where something went wrong",
      "How users feelOnly sessions where the user showed a feeling",
      "What the AI didEvery session, grouped by the agent's own steps: tools, retries, hand-oversNew",
    ]);
    reads.map = {
      data: { ...payload, meta: { ...payload.meta, state: "sorting" } },
      isLoading: false,
      isError: false,
    };
    fireEvent.click(
      within(menu).getByRole("menuitem", { name: /Where AI falls short/ }),
    );
    expect(reads.asked.at(-1).params).toMatchObject({ lens: "short" });
    // The picked grouping can't be drawn yet: the card says so and keeps
    // Map of, to pick another.
    expect(
      screen.getByText("Map appears when this grouping finishes sorting"),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Map of: Where AI falls short" }),
    ).toBeVisible();
  });

  it("opens the full view on the grouping Map of draws", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = { data: payload, isLoading: false, isError: false };
    const onOpenFull = vi.fn();
    card({ lens: "want", onOpenFull });
    const openFull = () =>
      fireEvent.click(screen.getByRole("button", { name: "Open full view" }));
    // The page's own grouping: nothing picked.
    openFull();
    expect(onOpenFull).toHaveBeenLastCalledWith(null);
    fireEvent.click(
      screen.getByRole("button", { name: "Map of: What users want" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: /What the AI did/ }));
    openFull();
    expect(onOpenFull).toHaveBeenLastCalledWith("did");
  });

  // The page went from What users want to Where AI falls short, and the card
  // below it stayed on the map of the first.
  it("goes with the page to another grouping, whatever was picked on it", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    // Each read answers with the grouping it was asked for.
    const answers = (lens) => {
      const data = { ...payload, meta: { ...payload.meta, lens } };
      reads.map = { data, isLoading: false, isError: false };
    };
    const page = (lens) => (
      <MemoryRouter>
        <ThemeProvider theme={theme}>
          <MapCard
            projectId="p1"
            lens={lens}
            end="2026-12-15T00:00:00Z"
            onOpenFull={vi.fn()}
            onOpenTopic={vi.fn()}
          />
        </ThemeProvider>
      </MemoryRouter>
    );
    const drawn = (lens, name) => {
      expect(reads.asked.at(-1).params).toMatchObject({ lens });
      expect(
        screen.getByRole("button", { name: `Map of: ${name}` }),
      ).toBeVisible();
    };
    answers("want");
    const { rerender } = render(page("want"));
    drawn("want", "What users want");
    answers("short");
    rerender(page("short"));
    drawn("short", "Where AI falls short");
    // One picked on the card stays until the page goes on.
    fireEvent.click(
      screen.getByRole("button", { name: "Map of: Where AI falls short" }),
    );
    answers("did");
    fireEvent.click(screen.getByRole("menuitem", { name: /What the AI did/ }));
    drawn("did", "What the AI did");
    rerender(page("short"));
    drawn("did", "What the AI did");
    answers("feel");
    rerender(page("feel"));
    drawn("feel", "How users feel");
  });

  // "code" left one topic in the table, and the card drew all of them.
  it("fades the topics a search by name leaves out", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = { data: payload, isLoading: false, isError: false };
    const { container } = card({ query: " promo " });
    expect(
      screen.getByText("1 topic matches “promo”. The others are faded."),
    ).toBeVisible();
    expect(screen.queryByText("● 33% unresolved")).toBeNull();
    const faded = container.querySelectorAll('path[opacity="0.12"]');
    expect(faded).toHaveLength(1);
    expect(screen.getByRole("button", { name: /^Refunds/ })).toHaveStyle({
      opacity: "0.4",
    });
    cleanup();
    // None found: the map stays whole, and says so.
    const none = card({ query: "zzz" });
    expect(
      screen.getByText("No topic on the map matches “zzz”."),
    ).toBeVisible();
    expect(none.container.querySelector('path[opacity="0.12"]')).toBeNull();
  });

  it("leaves itself out when there is no map to draw", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    reads.map = {
      data: { ...payload, meta: { ...payload.meta, state: "sorting" } },
      isLoading: false,
      isError: false,
    };
    const { container } = card();
    expect(container).toBeEmptyDOMElement();
  });

  it("offers a retry when the map can't be read", () => {
    vi.stubGlobal("IntersectionObserver", OnScreen);
    const refetch = vi.fn();
    reads.map = { data: undefined, isLoading: false, isError: true, refetch };
    card();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalled();
  });
});

describe("the answer line", () => {
  it("marks its bad part, and reads plainly without one", () => {
    const line = (answer) => (
      <ThemeProvider theme={theme}>
        <AnswerLine answer={answer} />
      </ThemeProvider>
    );
    const { rerender } = render(
      line({ text: "Refunds · 33% unresolved", bad: null }),
    );
    expect(screen.getByText("Refunds · 33% unresolved")).toBeInTheDocument();
    rerender(line({ text: "", bad: null }));
    expect(screen.queryByText(/Refunds/)).toBeNull();
  });
});
