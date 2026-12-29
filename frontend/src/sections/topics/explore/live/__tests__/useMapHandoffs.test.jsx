import { renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));

import { enqueueSnackbar } from "notistack";
import { readHandoff } from "src/sections/projects/observeHandoff";
import { MAP_ID_LINK_MAX } from "../mapPanelModel";
import { useMapHandoffs } from "../useMapHandoffs";

// The map's Open in Sessions: a group or a selection mostly in one topic
// opens the list filtered "Topic is <name>" (the list's server narrows it,
// at any size); only a few dots go by id, as the list takes 64 at most.

const REFUND_ID = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";
const PROMO_ID = "1c6d4b2f-8e3a-4d9b-8f72-4a3b2c1d0e9f";
const REFUNDS = {
  id: "c1",
  topic_id: REFUND_ID,
  name: "Refund status",
  kind: "topic",
};
const PROMO = {
  id: "c2",
  topic_id: PROMO_ID,
  name: "Promo code",
  kind: "topic",
};
const EMERGING = { id: "c3", topic_id: null, name: "New", kind: "emerging" };

const dots = (source, n) =>
  Array.from({ length: n }, (_, i) => ({
    id: `${source.id}-${i}`,
    source,
    sessions: 1,
    day: "2026-12-12",
  }));

function handoffs(unit = "sessions", extra = {}) {
  const onNavigate = vi.fn();
  const { result } = renderHook(() =>
    useMapHandoffs({
      projectId: "p1",
      lens: "want",
      meta: { unit, unit_label: { one: "session", many: "sessions" } },
      onNavigate,
      ...extra,
    }),
  );
  const { sessions, ask } = result.current;
  return { open: sessions, ask, onNavigate };
}

const landed = (onNavigate) => new URL(onNavigate.mock.calls[0][0], "http://x");
const toasts = () => vi.mocked(enqueueSnackbar).mock.calls.map((c) => c[0]);

beforeEach(() => {
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("Open in Sessions from the map", () => {
  it("opens a group's topic as a Topic is filter, never by 200 ids", () => {
    const { open, onNavigate } = handoffs();
    open(dots(REFUNDS, 200), REFUNDS);
    const url = landed(onNavigate);
    expect(url.pathname).toBe("/dashboard/observe/p1/sessions");
    expect(url.searchParams.get("topic")).toBe(`want:${REFUND_ID}`);
    expect(url.searchParams.get("topicName")).toBe("Refund status");
    expect(url.searchParams.get("topicBack")).toBe(
      `/dashboard/insights/p1/topics/want/${REFUND_ID}?source=live`,
    );
    expect(url.searchParams.has("observeLinkFilter")).toBe(false);
    expect(toasts()).toEqual([]);
  });

  it("opens the Trace list where the project counts calls or runs", () => {
    const { open, onNavigate } = handoffs("traces");
    open(dots(REFUNDS, 5), REFUNDS);
    const url = landed(onNavigate);
    expect(url.pathname).toBe("/dashboard/observe/p1/llm-tracing");
    expect(url.searchParams.get("topic")).toBe(`want:${REFUND_ID}`);
  });

  // The map reads two weeks and counts the one drawn: a list of both held
  // about twice what the group said.
  it("lists the days drawn, while Ask reads the whole of the map's window", () => {
    const end = "2026-12-15T00:00:00.000Z";
    const range = { start: "2026-12-01T00:00:00.000Z", end, filters: [] };
    const drawn = { start: "2026-12-08T00:00:00.000Z", end };
    const listed = (points, topic, picked) => {
      const { open, onNavigate } = handoffs("sessions", { range, drawn });
      open(points, topic, picked);
      const { searchParams } = landed(onNavigate);
      const dates = JSON.parse(searchParams.get("sessionDateFilter"));
      return dates.dateFilter.map((at) => new Date(at).toISOString());
    };
    const week = [drawn.start, end];
    expect(listed(dots(REFUNDS, 5), REFUNDS)).toEqual(week);
    // A selection mostly in one topic opens the same list.
    expect(listed(dots(REFUNDS, 5), null, true)).toEqual(week);
    const { ask, onNavigate } = handoffs("sessions", { range, drawn });
    ask(dots(REFUNDS, 5), REFUNDS);
    const seed = readHandoff(landed(onNavigate).searchParams.get("seed"));
    expect(seed.window).toEqual([range.start, end]);
  });

  it("opens a selection mostly in one topic as that topic, saying how much", () => {
    const { open, onNavigate } = handoffs();
    open([...dots(REFUNDS, 287), ...dots(PROMO, 25)], null, true);
    const url = landed(onNavigate);
    expect(url.searchParams.get("topic")).toBe(`want:${REFUND_ID}`);
    expect(toasts()).toEqual([
      "Opened Topic is Refund status · 287 of the 312 selected are in it",
    ]);
  });

  it("says a large selection spans several topics instead of opening it", () => {
    const { open, onNavigate } = handoffs();
    open([...dots(REFUNDS, 50), ...dots(PROMO, 50)], null, true);
    expect(onNavigate).not.toHaveBeenCalled();
    expect(toasts()).toEqual([
      "This selection spans 2 groups; open one from its panel",
    ]);
  });

  // The design opens a selection only as its topic; a list of a few ids
  // opened empty where the map's units have no rows of their own.
  it("says a small mixed selection spans groups too, as the design does", () => {
    const { open, onNavigate } = handoffs();
    const picked = [...dots(REFUNDS, 32), ...dots(PROMO, 32)];
    expect(picked).toHaveLength(MAP_ID_LINK_MAX);
    open(picked, null, true);
    expect(onNavigate).not.toHaveBeenCalled();
    expect(toasts()).toEqual([
      "This selection spans 2 groups; open one from its panel",
    ]);
  });

  it("keeps a group with no topic page to its few dots", () => {
    const small = handoffs();
    small.open(dots(EMERGING, 10), EMERGING);
    const url = landed(small.onNavigate);
    expect(url.searchParams.has("observeLinkFilter")).toBe(true);
    const large = handoffs();
    large.open(dots(EMERGING, MAP_ID_LINK_MAX + 1), EMERGING);
    expect(large.onNavigate).not.toHaveBeenCalled();
    expect(toasts()).toEqual([
      "This group has no topic page yet; ask about it instead",
    ]);
  });
});

// Ask about these on a selection: the selected units are asked, with the
// question of the topic most of them sit in, as the design's askAbout does.
describe("Ask about a selection", () => {
  const asked = (points) => {
    const onNavigate = vi.fn();
    const { result } = renderHook(() =>
      useMapHandoffs({
        projectId: "p1",
        lens: "want",
        meta: {
          unit: "sessions",
          unit_label: { one: "session", many: "sessions" },
        },
        onNavigate,
      }),
    );
    result.current.ask(points, null);
    const seed = readHandoff(landed(onNavigate).searchParams.get("seed"));
    return { seed, question: seed.questions[0].question };
  };

  it("asks the question of the topic most of it sits in", () => {
    const { seed, question } = asked([
      ...dots(REFUNDS, 80),
      ...dots(PROMO, 20),
    ]);
    expect(question).toBe("Was the request for “Refund status” resolved?");
    // Still the selected units, not the whole topic.
    expect(seed.population).toHaveLength(100);
    expect(seed.topic).toBeUndefined();
  });

  it("asks the general question of a mixed selection", () => {
    const { question } = asked([...dots(REFUNDS, 50), ...dots(PROMO, 50)]);
    expect(question).toBe("Did the agent do what the user asked?");
  });

  it("asks the general question of a group with no topic page", () => {
    const { question } = asked(dots(EMERGING, 10));
    expect(question).toBe("Did the agent do what the user asked?");
  });
});
