import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import { enqueueSnackbar } from "notistack";
import ChangeMarkers, {
  MAX_MARKERS,
  allChanges,
  changeMarkers,
  placeLabels,
  plotRightGap,
  projectChanges,
} from "../ChangeMarkers";
import {
  MODEL_EVENT,
  PROMPT_CAUSE_SOURCES,
  PROMPT_EVENT,
  explanation,
} from "./whyFixtures";

const theme = createTheme({ palette: palette("light") });

// The window the fixture's request covers.
const FROM = Date.parse("2026-11-18T00:00:00+00:00");
const TO = Date.parse("2026-12-02T00:00:00+00:00");
const ONSET = Date.parse("2026-11-24T22:00:00+00:00");
const RANGE = { from: FROM, to: TO };

// A change no strip row names.
const change = (id, kind, at, label) => ({
  id,
  kind,
  at,
  label,
  ramp: null,
  origin: `span attribute ${kind}`,
  ref: id,
  diff: null,
});

// A release read from the release markers.
const release = (id, at, label) => ({
  id,
  kind: "agent",
  at,
  label,
  ramp: null,
  origin: "from release markers",
  ref: id,
  diff: null,
});

const withEvents = (extra, result = {}) => {
  const base = explanation().result;
  return explanation({
    result: { events: [...base.events, ...extra], ...result },
  }).result;
};

// The fixture with its ruled-out model change 14h after the onset, near it.
const nearModel = () => {
  const base = explanation().result;
  return explanation({
    result: {
      events: base.events.map((event) =>
        event.id === MODEL_EVENT
          ? { ...event, at: "2026-11-25T12:00:00+00:00" }
          : event,
      ),
    },
  }).result;
};

// A partial verdict: no single cause, the prompt change the largest part.
const partial = () =>
  explanation({
    result: {
      cause_event_id: null,
      waterfall: [{ kind: "step", event_id: PROMPT_EVENT }],
      sources: PROMPT_CAUSE_SOURCES.map((row) =>
        row.source === "prompt" ? { ...row, state: "partly" } : row,
      ),
    },
  }).result;

const renderMarkers = (result, range = RANGE, plot = null) =>
  render(
    <ThemeProvider theme={theme}>
      <ChangeMarkers
        result={result}
        from={range.from}
        to={range.to}
        plot={plot}
      />
    </ThemeProvider>,
  );

describe("changeMarkers", () => {
  it("keeps at most three near the onset, the cause first", () => {
    const result = withEvents([
      change("kb:1", "kb", "2026-11-24T10:00:00+00:00", "Docs index"),
      change("tool:1", "tool", "2026-11-25T08:00:00+00:00", "Refund tool"),
      change("eval:1", "eval", "2026-11-23T12:00:00+00:00", "Tone v4"),
    ]);
    const markers = changeMarkers(result, RANGE);
    expect(markers).toHaveLength(MAX_MARKERS);
    // Left to right: the nearest change before, the cause on the onset, the
    // nearest change after. The model change the strip rules out landed
    // 35h after the onset, too far to count as near it.
    expect(markers.map((m) => m.label)).toEqual([
      "Docs index",
      "Prompt v2.4",
      "Refund tool",
    ]);
    expect(markers.map((m) => m.events[0].state)).toEqual(["", "Cause", ""]);
  });

  it("puts a group comparison's changes where they landed, with no onset", () => {
    // Two groups over the same days: the onset is only the window's first
    // point, so no change is near it or moved onto it, and none is main.
    const base = explanation().result;
    const result = explanation({
      result: {
        cause_event_id: null,
        waterfall: [],
        change: {
          ...base.change,
          onset: { t: "2026-11-18T00:00:00+00:00", delta: -31, p: 0.0001 },
          groups: {
            key: "attr:language",
            p: 0.0001,
            a: { value: "Spanish", level: 61, n: 494 },
            b: { value: "English", level: 92, n: 1200 },
          },
        },
      },
    }).result;
    const markers = changeMarkers(result, RANGE);
    expect(markers.map((m) => m.label)).toEqual([
      "Prompt v2.4",
      "claude-haiku-5-5",
    ]);
    const landed = (id) =>
      Date.parse(base.events.find((event) => event.id === id).at);
    expect(markers.map((m) => m.t)).toEqual([
      landed(PROMPT_EVENT),
      landed(MODEL_EVENT),
    ]);
    expect(markers.some((m) => m.main)).toBe(false);
  });

  it("keeps a ruled-out change only near the onset", () => {
    expect(
      changeMarkers(explanation().result, RANGE).map((m) => m.label),
    ).toEqual(["Prompt v2.4"]);
    expect(changeMarkers(nearModel(), RANGE).map((m) => m.label)).toEqual([
      "Prompt v2.4",
      "claude-haiku-5-5",
    ]);
  });

  it("marks only the cause as the main dot", () => {
    const markers = changeMarkers(nearModel(), RANGE);
    expect(markers.map((m) => [m.label, m.main])).toEqual([
      ["Prompt v2.4", true],
      ["claude-haiku-5-5", false],
    ]);
  });

  it("with only part causes, fills no dot and snaps none to the onset", () => {
    const result = partial();
    const [lead] = changeMarkers(result, RANGE);
    // The largest part still comes first, where it landed.
    expect(lead.label).toBe("Prompt v2.4");
    expect(lead.main).toBe(false);
    expect(lead.t).toBe(Date.parse("2026-11-24T22:10:00+00:00"));
    expect(lead.events[0].state).toBe("Part cause");

    renderMarkers(result);
    const dots = screen.getAllByTestId("why-change-marker");
    expect(dots.map((dot) => dot.getAttribute("data-fill"))).not.toContain(
      "filled",
    );
    expect(screen.queryByTestId("why-change-connector")).toBeNull();
  });

  it("reads a second measured change on one lane from the waterfall", () => {
    const earlier = change(
      "prompt:2",
      "prompt",
      "2026-11-24T12:00:00+00:00",
      "Prompt v2.3",
    );
    const result = withEvents([earlier], {
      waterfall: [
        { kind: "step", event_id: PROMPT_EVENT },
        { kind: "step", event_id: "prompt:2" },
      ],
    });
    const markers = changeMarkers(result, RANGE);
    const byLabel = Object.fromEntries(
      markers.map((m) => [m.label, m.events[0].state]),
    );
    // The strip's prompt row names only the cause.
    expect(byLabel).toEqual({
      "Prompt v2.4": "Cause",
      "Prompt v2.3": "Part cause",
    });
  });

  it("reads each change of a joint step as a part cause", () => {
    const routing = change(
      "gateway:1",
      "gateway",
      "2026-11-24T12:00:00+00:00",
      "Routing",
    );
    const result = withEvents([routing], {
      cause_event_id: null,
      waterfall: [{ kind: "joint", event_ids: [PROMPT_EVENT, "gateway:1"] }],
    });
    const marker = changeMarkers(result, RANGE).find(
      (m) => m.label === "Routing",
    );
    expect(marker.events[0].state).toBe("Part cause");
  });

  it("fills and snaps the pair that moved it together, its label kept", () => {
    // The A+B cost story: two marked changes 20 minutes apart, 14 hours
    // before the onset, read together; nothing named the cause. An earlier
    // change with a short label came first in time and took the room.
    const pair = [
      change(
        "model:marked-1",
        "model",
        "2026-11-24T08:00:00+00:00",
        "gpt-5.1 for product answers",
      ),
      change(
        "prompt:marked-2",
        "prompt",
        "2026-11-24T08:20:00+00:00",
        "Product answers prompt v3",
      ),
      change("tool:1", "tool", "2026-11-22T10:00:00+00:00", "tool slower"),
    ];
    const base = explanation().result;
    const result = explanation({
      result: {
        events: [...base.events.filter((e) => e.id !== PROMPT_EVENT), ...pair],
        cause_event_id: null,
        waterfall: [
          { kind: "joint", event_ids: ["model:marked-1", "prompt:marked-2"] },
        ],
        sources: [
          { source: "prompt", state: "partly", event_id: "prompt:marked-2" },
          { source: "model", state: "partly", event_id: "model:marked-1" },
        ],
      },
    }).result;
    const markers = changeMarkers(result, RANGE);
    const lead = markers.find((m) => m.main);
    expect(lead.label).toBe(
      "gpt-5.1 for product answers + Product answers prompt v3",
    );
    expect(lead.t).toBe(ONSET);
    expect(lead.events.map((e) => e.state)).toEqual([
      "Part cause",
      "Part cause",
    ]);
    // On a narrow plot the long label is cut, never dropped.
    const placed = placeLabels(markers, { left: 40, width: 420 });
    expect(placed.map((m) => m.key)).toContain(lead.key);

    renderMarkers(result);
    const dots = screen.getAllByTestId("why-change-marker");
    const filled = dots.filter((dot) => dot.dataset.fill === "filled");
    expect(filled).toHaveLength(1);
    expect(screen.getByTestId("why-change-connector")).toBeInTheDocument();
  });

  it("names a shared dot for its cause, not its first change", () => {
    const result = withEvents([
      change("gateway:1", "gateway", "2026-11-24T21:50:00+00:00", "Routing"),
    ]);
    renderMarkers(result);
    const dots = screen.getAllByTestId("why-change-marker");
    const dot = dots.find((item) => item.dataset.fill === "filled");
    expect(dot).toHaveAttribute(
      "aria-label",
      "Routing + Prompt v2.4, Nov 24, 22:10 UTC, Cause",
    );
  });

  it("snaps the cause onto the onset, not the minute it landed", () => {
    const [cause] = changeMarkers(explanation().result, RANGE);
    expect(cause.t).toBe(ONSET);
    expect(cause.frac).toBeCloseTo((ONSET - FROM) / (TO - FROM));
    // Its hover still gives the time it landed.
    expect(cause.events[0].when).toBe("Nov 24, 22:10 UTC");
  });

  it("leaves the cause where it landed when two stretches of days are compared", () => {
    // "vs the previous 7 days": the later week starts four days after it.
    const base = explanation().result;
    const split = "2026-11-29T00:00:00+00:00";
    const levels = [
      { start: "2026-11-22T00:00:00+00:00", end: split, mean: 92, n: 900 },
      { start: split, end: "2026-12-02T00:00:00+00:00", mean: 61, n: 700 },
    ];
    const result = {
      ...base,
      change: {
        ...base.change,
        onset: { ...base.change.onset, t: split },
        segments: levels,
      },
    };
    const landed = Date.parse("2026-11-24T22:10:00+00:00");
    const [cause] = changeMarkers(result, RANGE).filter((m) => m.main);
    expect(cause.label).toBe("Prompt v2.4");
    expect(cause.t).toBe(landed);
    expect(cause.frac).toBeCloseTo((landed - FROM) / (TO - FROM));
    // One that landed before the days drawn sits at their start.
    const later = { from: landed + 3600 * 1000, to: TO };
    const [first] = changeMarkers(result, later).filter((m) => m.main);
    expect(first.frac).toBe(0);
  });

  it("puts changes less than an hour apart on one dot, 'A + B'", () => {
    const result = withEvents([
      change("gateway:1", "gateway", "2026-11-24T22:40:00+00:00", "Routing"),
    ]);
    const [first] = changeMarkers(result, RANGE);
    expect(first.label).toBe("Prompt v2.4 + Routing");
    expect(first.main).toBe(true);
    expect(first.events.map((e) => e.id)).toEqual([PROMPT_EVENT, "gateway:1"]);
  });

  it("names a label once on a dot that holds it twice", () => {
    const result = withEvents([
      change(
        "gateway:1",
        "gateway",
        "2026-11-24T22:40:00+00:00",
        "Prompt v2.4",
      ),
    ]);
    const [first] = changeMarkers(result, RANGE);
    expect(first.label).toBe("Prompt v2.4");
    expect(first.events.map((e) => e.id)).toEqual([PROMPT_EVENT, "gateway:1"]);
    // Too close to tell apart on the plot: one dot, still named once.
    const later = withEvents([
      change(
        "gateway:1",
        "gateway",
        "2026-11-24T23:10:00+00:00",
        "Prompt v2.4",
      ),
    ]);
    const merged = changeMarkers(later, { ...RANGE, width: 700 });
    expect(merged.map((m) => m.label)).toEqual(["Prompt v2.4"]);
    expect(merged[0].events).toHaveLength(2);
  });

  it("keeps changes an hour or more apart on their own dots", () => {
    const result = withEvents([
      change("gateway:1", "gateway", "2026-11-24T23:10:00+00:00", "Routing"),
    ]);
    const labels = changeMarkers(result, RANGE).map((m) => m.label);
    expect(labels).toContain("Prompt v2.4");
    expect(labels).toContain("Routing");
  });

  it("groups changes by when they landed, not by the cause's place", () => {
    // 55 minutes after the cause landed, 65 after the onset it is drawn on.
    const result = withEvents([
      change("gateway:1", "gateway", "2026-11-24T23:05:00+00:00", "Routing"),
    ]);
    expect(changeMarkers(result, RANGE).map((m) => [m.label, m.t])).toEqual([
      ["Prompt v2.4 + Routing", ONSET],
    ]);
  });

  it("keeps a cause that landed hours before the onset with its neighbour", () => {
    const base = explanation().result;
    const early = base.events.map((event) =>
      event.id === PROMPT_EVENT
        ? { ...event, at: "2026-11-24T19:00:00+00:00" }
        : event,
    );
    const neighbour = change(
      "gateway:1",
      "gateway",
      "2026-11-24T19:40:00+00:00",
      "Routing",
    );
    const result = explanation({
      result: { events: [...early, neighbour] },
    }).result;
    const markers = changeMarkers(result, RANGE);
    expect(markers.map((m) => [m.label, m.main, m.t])).toEqual([
      ["Prompt v2.4 + Routing", true, ONSET],
    ]);
  });

  it("puts dots too close to tell apart on the plot on one", () => {
    const result = withEvents([
      change("gateway:1", "gateway", "2026-11-24T23:10:00+00:00", "Routing"),
    ]);
    // 14 days over 700px: the 70 minutes between them are about 2px.
    const markers = changeMarkers(result, { ...RANGE, width: 700 });
    expect(markers.map((m) => [m.label, m.main])).toEqual([
      ["Prompt v2.4 + Routing", true],
    ]);
    expect(markers[0].t).toBe(ONSET);
    expect(markers[0].events.map((e) => e.id)).toEqual([
      PROMPT_EVENT,
      "gateway:1",
    ]);
  });

  it("leaves out an unnamed change far from the onset", () => {
    const result = withEvents([
      change("kb:1", "kb", "2026-11-19T00:00:00+00:00", "Docs index"),
    ]);
    const labels = changeMarkers(result, RANGE).map((m) => m.label);
    expect(labels).not.toContain("Docs index");
  });

  it("draws nothing outside the plot, and nothing with no onset in it", () => {
    // The plot ends before the model change, near the onset as it is.
    const short = { from: FROM, to: Date.parse("2026-11-25T06:00:00Z") };
    expect(
      changeMarkers(nearModel(), short).map((m) => m.events[0].id),
    ).not.toContain(MODEL_EVENT);
    const noOnset = explanation({
      result: { change: { onset: null, segments: [], is_noise: true } },
    }).result;
    expect(changeMarkers(noOnset, RANGE)).toEqual([]);
    const later = { from: Date.parse("2026-11-25T00:00:00Z"), to: TO };
    expect(changeMarkers(explanation().result, later)).toEqual([]);
    expect(changeMarkers(explanation().result, {})).toEqual([]);
  });
});

describe("placeLabels", () => {
  const PLOT = { left: 0, width: 700 };
  const marker = (key, frac, label, main = false) => ({
    key,
    frac,
    label,
    main,
    events: [],
  });

  it("puts a label right, else left, and drops a dot with no room", () => {
    const placed = placeLabels(
      [
        marker("cause", 0.5, "Prompt v2.4", true),
        // Its label would run over the cause's on either side.
        marker("crowded", 0.52, "A label too long to fit anywhere"),
        // Near the right edge: its label turns to the left.
        marker("edge", 0.99, "Routing"),
      ],
      PLOT,
    );
    expect(placed.map((m) => [m.key, m.onLeft])).toEqual([
      ["cause", false],
      ["edge", true],
    ]);
    expect(placed[0].x).toBe(350);
  });

  it("always keeps the main dot, its label cut to the room left", () => {
    const [main] = placeLabels([marker("cause", 0.5, "Prompt v2.4", true)], {
      left: 0,
      width: 40,
    });
    expect(main.key).toBe("cause");
    expect(main.maxWidth).toBe(10);
  });

  it("keeps labels clear of a limit short of the plot's right edge", () => {
    // Room for the label right of its dot on the plot, but not before the
    // limit: it turns to the left.
    const [edge] = placeLabels([marker("edge", 0.9, "Routing", true)], {
      ...PLOT,
      limit: 640,
    });
    expect(edge.onLeft).toBe(true);
    // A dot whose label fits nowhere before the limit is left out.
    const placed = placeLabels(
      [
        marker("cause", 0.5, "Prompt v2.4", true),
        marker("late", 0.97, "Routing"),
      ],
      { ...PLOT, limit: 600 },
    );
    expect(placed.map((m) => m.key)).toEqual(["cause"]);
    // No limit: the plot's own edge, as before.
    const [free] = placeLabels([marker("edge", 0.9, "Routing", true)], {
      ...PLOT,
      limit: null,
    });
    expect(free.onLeft).toBe(false);
  });

  it("turns the main label left when only that keeps a change a day after", () => {
    // A saved explanation's own numbers: the drop starts Dec 12, the cause
    // landed the minute before, and a new kind of request came a day after.
    const result = {
      change: { onset: { t: "2026-12-12T00:00:00+00:00", direction: "down" } },
      cause_event_id: "prompt:v24",
      events: [
        change(
          "prompt:v24",
          "prompt",
          "2026-12-11T23:59:00+00:00",
          "Prompt v2.4",
        ),
        change(
          "traffic:cancel",
          "traffic",
          "2026-12-13T00:00:00+00:00",
          "Cancel subscription",
        ),
      ],
      sources: [
        { source: "prompt", state: "cause", event_id: "prompt:v24" },
        { source: "traffic", state: "after", event_id: "traffic:cancel" },
      ],
    };
    const range = {
      from: Date.parse("2026-12-05T00:00:00Z"),
      to: Date.parse("2026-12-19T00:00:00Z"),
    };
    const markers = changeMarkers(result, range);
    expect(markers.map((m) => m.label)).toEqual([
      "Prompt v2.4",
      "Cancel subscription",
    ]);
    // The chart's plot, about 72px a day: right of the cause's dot, its
    // label leaves the next day's change no room on either side.
    const placed = placeLabels(markers, { left: 48, width: 1016, limit: 1180 });
    expect(placed.map((m) => [m.label, m.onLeft])).toEqual([
      ["Prompt v2.4", true],
      ["Cancel subscription", false],
    ]);
    expect(placed[1].events[0].state).toBe("Came after");
    // With room for both to the right, the main label stays right.
    const wide = placeLabels(markers, { left: 48, width: 2400 });
    expect(wide.map((m) => m.onLeft)).toEqual([false, false]);
  });

  it("places dots on the plot's edges", () => {
    const [last] = placeLabels([marker("cause", 1, "Prompt v2.4", true)], PLOT);
    expect(last.onLeft).toBe(true);
    expect(last.maxWidth).toBeGreaterThan(0);
    const placed = placeLabels(
      [marker("cause", 0, "Prompt v2.4", true), marker("next", 0.5, "Routing")],
      PLOT,
    );
    expect(placed.map((m) => [m.key, m.onLeft])).toEqual([
      ["cause", false],
      ["next", false],
    ]);
  });
});

describe("ChangeMarkers", () => {
  it("draws the cause filled with a dashed line up, the others hollow", () => {
    renderMarkers(nearModel());
    const row = screen.getByTestId("why-change-markers");
    const dots = within(row).getAllByTestId("why-change-marker");
    expect(dots.map((dot) => dot.getAttribute("data-fill"))).toEqual([
      "filled",
      "hollow",
    ]);
    expect(screen.getAllByTestId("why-change-connector")).toHaveLength(1);
    expect(within(row).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(row).getByText("claude-haiku-5-5")).toBeInTheDocument();
  });

  it("runs the dashed line up to the plot once the chart reports it", () => {
    renderMarkers(explanation().result, RANGE, {
      left: 48,
      width: 700,
      bottom: 190,
    });
    const line = screen.getByTestId("why-change-connector");
    expect(getComputedStyle(line).top).toBe("190px");
    const dot = screen.getByTestId("why-change-marker");
    expect(parseFloat(getComputedStyle(dot).left)).toBeCloseTo(
      48 + ((ONSET - FROM) / (TO - FROM)) * 700,
    );
  });

  it("names each dot with its label, time and what the run found", () => {
    renderMarkers(nearModel());
    expect(
      screen.getByRole("button", {
        name: "Prompt v2.4, Nov 24, 22:10 UTC, Cause",
      }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", {
        name: "claude-haiku-5-5, Nov 25, 12:00 UTC, Not it",
      }),
    ).toBeInTheDocument();
  });

  it("shows the time, the state word and the origin on hover", async () => {
    renderMarkers(explanation().result);
    fireEvent.mouseOver(
      screen.getByRole("button", {
        name: "Prompt v2.4, Nov 24, 22:10 UTC, Cause",
      }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Nov 24, 22:10 UTC · Cause");
    expect(tip).toHaveTextContent("Prompt v2.4");
    expect(tip).toHaveTextContent("span attribute prompt_version");
  });

  it("lists both changes in the hover of a shared dot", async () => {
    renderMarkers(
      withEvents([
        change("gateway:1", "gateway", "2026-11-24T22:40:00+00:00", "Routing"),
      ]),
    );
    fireEvent.mouseOver(
      screen.getByRole("button", { name: /^Prompt v2\.4 \+ Routing,/ }),
    );
    const tip = await screen.findByRole("tooltip");
    expect(within(tip).getByText("Prompt v2.4")).toBeInTheDocument();
    expect(within(tip).getByText("Routing")).toBeInTheDocument();
    expect(within(tip).getByText("Nov 24, 22:40 UTC")).toBeInTheDocument();
  });

  it("scrolls to the cause row on a click, when the page shows one", () => {
    const scrollIntoView = vi.fn();
    const row = document.createElement("div");
    row.setAttribute("data-testid", "why-cause-row");
    row.setAttribute("data-event", PROMPT_EVENT);
    row.scrollIntoView = scrollIntoView;
    document.body.appendChild(row);
    try {
      renderMarkers(explanation().result);
      fireEvent.click(
        screen.getByRole("button", {
          name: "Prompt v2.4, Nov 24, 22:10 UTC, Cause",
        }),
      );
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
    } finally {
      row.remove();
    }
  });

  it("does nothing on a click when its change has no cause row", () => {
    // The page shows a row for the cause only.
    const scrollIntoView = vi.fn();
    const row = document.createElement("div");
    row.setAttribute("data-testid", "why-cause-row");
    row.setAttribute("data-event", PROMPT_EVENT);
    row.scrollIntoView = scrollIntoView;
    document.body.appendChild(row);
    try {
      renderMarkers(nearModel());
      fireEvent.click(
        screen.getByRole("button", {
          name: "claude-haiku-5-5, Nov 25, 12:00 UTC, Not it",
        }),
      );
      expect(scrollIntoView).not.toHaveBeenCalled();
    } finally {
      row.remove();
    }
  });

  it("ends 'All changes' where the plot ends", () => {
    const plot = { left: 48, width: 700, bottom: 190, outer: 780 };
    expect(plotRightGap(plot)).toBe(32);
    // Until the chart reports its whole box: the row's own right end.
    expect(plotRightGap({ left: 48, width: 700, bottom: 190 })).toBe(0);
    expect(plotRightGap(null)).toBe(0);
    renderMarkers(explanation().result, RANGE, plot);
    const button = screen.getByTestId("why-all-changes");
    expect(getComputedStyle(button).right).toBe("32px");
  });

  it("gives 'All changes' a line of its own where it would cover the main dot", () => {
    // The row and the button as wide as a browser lays them out.
    const width = vi
      .spyOn(HTMLElement.prototype, "offsetWidth", "get")
      .mockImplementation(function wide() {
        const id = this.dataset.testid;
        if (id === "why-change-markers") return 390;
        return id === "why-all-changes" ? 100 : 0;
      });
    try {
      // A phone's chart: the cause's dot, 288px in, is where the button is.
      const range = { from: FROM, to: ONSET + (ONSET - FROM) / 3 };
      const phone = { left: 60, width: 304, bottom: 190, outer: 390 };
      const { unmount } = renderMarkers(explanation().result, range, phone);
      const button = screen.getByTestId("why-all-changes");
      expect(getComputedStyle(button).top).toBe("38px");
      expect(
        getComputedStyle(screen.getByTestId("why-change-markers")).height,
      ).toBe("48px");
      // Its label is whole, and the dashed line still ends at the dot.
      const label = screen.getByTestId("why-change-label");
      expect(label).toHaveTextContent("Prompt v2.4");
      expect(parseFloat(getComputedStyle(label).maxWidth)).toBeGreaterThan(76);
      expect(
        getComputedStyle(screen.getByTestId("why-change-connector")).bottom,
      ).toBe("39px");
      unmount();
      // On a wide chart it stays on the dots' line.
      width.mockImplementation(function wide() {
        const id = this.dataset.testid;
        if (id === "why-change-markers") return 1200;
        return id === "why-all-changes" ? 100 : 0;
      });
      const desk = { left: 60, width: 1100, bottom: 190, outer: 1200 };
      renderMarkers(explanation().result, range, desk);
      expect(getComputedStyle(screen.getByTestId("why-all-changes")).top).toBe(
        "14px",
      );
    } finally {
      width.mockRestore();
    }
  });

  it("renders nothing with no changes to mark", () => {
    const noOnset = explanation({
      result: { change: { onset: null, segments: [], is_noise: true } },
    }).result;
    renderMarkers(noOnset);
    expect(screen.queryByTestId("why-change-markers")).toBeNull();
    expect(screen.queryByTestId("why-all-changes")).toBeNull();
  });
});

describe("All changes", () => {
  // Five changes: the fixture's two and three more, one far from the onset.
  const many = () =>
    withEvents([
      change("kb:1", "kb", "2026-11-19T00:00:00+00:00", "Docs index"),
      change("tool:1", "tool", "2026-11-25T08:00:00+00:00", "Refund tool"),
      change("eval:1", "eval", "2026-11-23T12:00:00+00:00", "Tone v4"),
    ]);

  it("lists every change in the order they landed, with what the run found", () => {
    const changes = allChanges(many());
    expect(changes.map((c) => c.label)).toEqual([
      "Docs index",
      "Tone v4",
      "Prompt v2.4",
      "Refund tool",
      "claude-haiku-5-5",
    ]);
    const prompt = changes.find((c) => c.id === PROMPT_EVENT);
    expect(prompt).toMatchObject({
      kind: "prompt",
      day: "Nov 24",
      when: "Nov 24, 22:10 UTC",
      state: "Cause",
    });
    expect(changes.find((c) => c.id === MODEL_EVENT).state).toBe("Not it");
    // A change the strip names nothing about.
    expect(changes.find((c) => c.id === "kb:1").state).toBe("");
    // A change with no time is left out.
    expect(
      allChanges(withEvents([change("x:1", "kb", "not a time", "Broken")])).map(
        (c) => c.id,
      ),
    ).not.toContain("x:1");
  });

  it("counts every change at the row's right end, not only the dots", () => {
    renderMarkers(many());
    const row = screen.getByTestId("why-change-markers");
    expect(
      within(row).getAllByTestId("why-change-marker").length,
    ).toBeLessThanOrEqual(MAX_MARKERS);
    const button = within(row).getByRole("button", {
      name: "All changes (5)",
    });
    expect(button).toHaveAttribute("aria-haspopup", "dialog");
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("gives no count while the project's two weeks are being read", () => {
    const draw = (recent) => (
      <ThemeProvider theme={theme}>
        <ChangeMarkers
          result={many()}
          from={RANGE.from}
          to={RANGE.to}
          recent={recent}
        />
      </ThemeProvider>
    );
    const { rerender } = render(
      draw({ events: null, range: null, loading: true }),
    );
    // The run's own five would turn into the project's count on arrival.
    expect(
      screen.getByRole("button", { name: "All changes" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /All changes \(/ })).toBeNull();
    // A read that failed or was never made leaves the run's own count.
    rerender(draw({ events: null, range: null, loading: false }));
    expect(
      screen.getByRole("button", { name: "All changes (5)" }),
    ).toBeInTheDocument();
  });

  it("opens the list, each change with its lane, day and what the run found", () => {
    renderMarkers(many());
    fireEvent.click(screen.getByRole("button", { name: "All changes (5)" }));
    const dialog = screen.getByRole("dialog", { name: "All changes" });
    const rows = within(dialog).getAllByTestId("why-all-changes-row");
    expect(rows).toHaveLength(5);
    expect(rows[2]).toHaveTextContent("Prompt v2.4");
    // Each lane by its full name, as What changed's list says it.
    expect(rows[2]).toHaveTextContent("Prompts · Cause");
    expect(rows[2]).toHaveTextContent("Nov 24");
    expect(rows[0]).toHaveTextContent("Docs index");
    expect(rows[0]).toHaveTextContent(/^Docs indexKnowledge baseNov 19$/);
  });

  it("says what a change with no row on the page is, in a toast", () => {
    renderMarkers(many());
    fireEvent.click(screen.getByRole("button", { name: "All changes (5)" }));
    const dialog = screen.getByRole("dialog", { name: "All changes" });
    const [docs] = within(dialog).getAllByTestId("why-all-changes-row");
    expect(docs).toHaveAttribute("data-goes", "toast");
    fireEvent.click(docs);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Docs index · Nov 19, 00:00 UTC · Knowledge base · span attribute kb",
      { variant: "info" },
    );
  });

  it("goes to a change's cause row from the list, and closes it", () => {
    const scrollIntoView = vi.fn();
    const row = document.createElement("div");
    row.setAttribute("data-testid", "why-cause-row");
    row.setAttribute("data-event", PROMPT_EVENT);
    row.scrollIntoView = scrollIntoView;
    document.body.appendChild(row);
    try {
      renderMarkers(many());
      fireEvent.click(screen.getByRole("button", { name: "All changes (5)" }));
      const dialog = screen.getByRole("dialog", { name: "All changes" });
      // Every row is a button; only the change with a row on the page goes
      // there.
      const goes = within(dialog)
        .getAllByTestId("why-all-changes-row")
        .filter((item) => item.getAttribute("data-goes") === "row");
      expect(goes).toHaveLength(1);
      expect(goes[0]).toHaveTextContent("Prompt v2.4");
      fireEvent.click(goes[0]);
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      expect(
        screen.getByRole("button", { name: "All changes (5)" }),
      ).toHaveAttribute("aria-expanded", "false");
    } finally {
      row.remove();
    }
  });
});

describe("All changes from the project's two weeks", () => {
  // The events read What changed lists: the version the run named
  // as the cause, seen at another id; a label moved onto it; a change the
  // run never saw.
  const VERSION = "prompt:3f1c9a52-0000-4000-8000-000000000024:20261124T2300";
  const RECENT = {
    events: [
      {
        id: "kb:9:20261120T0000",
        kind: "kb",
        at: "2026-11-20T00:00:00+00:00",
        label: "Shipping FAQ",
        origin: "from marked changes",
      },
      {
        id: "prompt:label-7:20261125T0100",
        kind: "prompt",
        at: "2026-11-25T01:00:00+00:00",
        label: "Production → v2.4",
        ref: "3f1c9a52-0000-4000-8000-000000000024",
        origin: "from Prompts",
      },
      {
        id: VERSION,
        kind: "prompt",
        at: "2026-11-24T23:00:00+00:00",
        label: "support prompt v2.4",
        ref: "3f1c9a52-0000-4000-8000-000000000024",
        origin: "from Prompts",
      },
      {
        id: MODEL_EVENT,
        kind: "model",
        at: "2026-11-26T09:00:00+00:00",
        label: "claude-haiku-5-5",
        origin: "from span model and provider",
      },
    ],
    range: {
      start: "2026-11-18T00:00:00.000Z",
      end: "2026-12-02T00:00:00.000Z",
    },
  };

  it("lists every change of the two weeks with what this run found", () => {
    const rows = projectChanges(explanation().result, RECENT.events);
    expect(rows.map((row) => row.label)).toEqual([
      "Shipping FAQ",
      "support prompt v2.4",
      "Production → v2.4",
      "claude-haiku-5-5",
    ]);
    // The version is the run's cause, under the id the run saved it at.
    expect(rows[1]).toMatchObject({
      id: PROMPT_EVENT,
      key: VERSION,
      state: "Cause",
    });
    // A label moved onto it is a change of its own.
    expect(rows[2]).toMatchObject({ id: rows[2].key, state: "" });
    expect(rows[3].state).toBe("Not it");
    expect(rows[0].state).toBe("");
    expect(projectChanges(explanation().result, null)).toBeNull();
  });

  it("keeps only the run's cause of its own changes the two weeks no longer hold", () => {
    // An older explanation: the last two weeks hold only the FAQ change.
    // "All changes (N)" counts the project's two weeks on every run, as the
    // design defines a change; the run's cause stays listed so what it
    // found is never missing, but the change it ruled out no longer counts
    // (an older run read 9 beside the list's 5).
    const rows = projectChanges(
      explanation().result,
      RECENT.events.slice(0, 1),
    );
    expect(rows.map((row) => [row.label, row.state])).toEqual([
      ["Shipping FAQ", ""],
      ["Prompt v2.4", "Cause"],
    ]);
  });

  it("counts the two weeks alone, and lists an older cause apart from them", () => {
    render(
      <ThemeProvider theme={theme}>
        <ChangeMarkers
          result={explanation().result}
          from={FROM}
          to={TO}
          recent={{ ...RECENT, events: RECENT.events.slice(0, 1) }}
        />
      </ThemeProvider>,
    );
    // What changed says 1 change for the same days.
    fireEvent.click(screen.getByRole("button", { name: "All changes (1)" }));
    const named = (name) =>
      within(screen.getByRole("list", { name })).getAllByTestId(
        "why-all-changes-row",
      );
    expect(named("All changes")).toHaveLength(1);
    const [cause] = named("Found by this explanation on other days");
    expect(cause).toHaveTextContent("Prompt v2.4");
  });

  it("counts and lists the two weeks, its days in the title, and opens a row", () => {
    const onOpenRow = vi.fn();
    const row = document.createElement("div");
    row.setAttribute("data-testid", "why-ruled-out-row");
    row.setAttribute("data-event", MODEL_EVENT);
    document.body.appendChild(row);
    try {
      render(
        <ThemeProvider theme={theme}>
          <ChangeMarkers
            result={explanation().result}
            from={FROM}
            to={TO}
            recent={RECENT}
            onOpenRow={onOpenRow}
          />
        </ThemeProvider>,
      );
      fireEvent.click(screen.getByRole("button", { name: "All changes (4)" }));
      const dialog = screen.getByRole("dialog", {
        name: "All changes · Last 14 days",
      });
      expect(
        within(dialog).getByTestId("why-all-changes-days"),
      ).toHaveTextContent(/^Nov 18 – Dec 1$/);
      const rows = within(dialog).getAllByTestId("why-all-changes-row");
      expect(rows).toHaveLength(4);
      // The ruled-out model has its row on the page: it opens there.
      expect(rows[3]).toHaveAttribute("data-goes", "row");
      fireEvent.click(rows[3]);
      expect(onOpenRow).toHaveBeenCalledWith(MODEL_EVENT);
    } finally {
      row.remove();
    }
  });

  it("says what the two weeks' list leaves out", () => {
    const draw = (recent) => (
      <ThemeProvider theme={theme}>
        <ChangeMarkers
          result={explanation().result}
          from={FROM}
          to={TO}
          recent={recent}
        />
      </ThemeProvider>
    );
    const { rerender } = render(draw({ ...RECENT, partial: ["Speech"] }));
    fireEvent.click(screen.getByRole("button", { name: "All changes (4)" }));
    expect(screen.getByTestId("why-all-changes-partial")).toHaveTextContent(
      /^Speech changes not checked: too much data$/,
    );
    // Nothing to say when all of it was checked, or while the list is the
    // run's own changes.
    rerender(draw({ ...RECENT, partial: [] }));
    expect(screen.queryByTestId("why-all-changes-partial")).toBeNull();
    rerender(draw({ events: null, range: null, partial: ["Speech"] }));
    expect(screen.queryByTestId("why-all-changes-partial")).toBeNull();
  });

  it("does not count the run's own changes as all of them when a lane went unread", () => {
    const own = allChanges(explanation().result);
    render(
      <ThemeProvider theme={theme}>
        <ChangeMarkers
          result={explanation().result}
          from={FROM}
          to={TO}
          recent={{
            events: null,
            range: null,
            partial: [],
            short: true,
            unread: ["Prompt"],
          }}
        />
      </ThemeProvider>,
    );
    expect(screen.queryByRole("button", { name: /All changes \(/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "All changes" }));
    // The list says whose changes it holds, and what could not be read.
    const dialog = screen.getByRole("dialog", {
      name: "Changes this explanation found",
    });
    expect(
      within(dialog).getByTestId("why-all-changes-partial"),
    ).toHaveTextContent(
      /^Prompt changes of the last 14 days could not be read$/,
    );
    expect(within(dialog).getAllByTestId("why-all-changes-row")).toHaveLength(
      own.length,
    );
  });

  it("opens the dot's row through the page, so it expands", () => {
    const onOpenRow = vi.fn();
    const row = document.createElement("div");
    row.setAttribute("data-testid", "why-cause-row");
    row.setAttribute("data-event", PROMPT_EVENT);
    document.body.appendChild(row);
    try {
      render(
        <ThemeProvider theme={theme}>
          <ChangeMarkers
            result={explanation().result}
            from={FROM}
            to={TO}
            onOpenRow={onOpenRow}
          />
        </ThemeProvider>,
      );
      fireEvent.click(
        screen.getByRole("button", {
          name: "Prompt v2.4, Nov 24, 22:10 UTC, Cause",
        }),
      );
      expect(onOpenRow).toHaveBeenCalledWith(PROMPT_EVENT);
    } finally {
      row.remove();
    }
  });
});

describe("A release saved beside the change it names", () => {
  // Saved before the explainer folded the two: the prompt version and its
  // release, the same label at the same minute.
  const twice = (result = {}) =>
    withEvents(
      [release("agent:v2.4", "2026-11-24T22:10:00+00:00", "Prompt v2.4")],
      result,
    );

  it("shows the change once, on its dot and in the list", () => {
    const result = twice();
    const markers = changeMarkers(result, RANGE);
    expect(markers.map((m) => m.label)).toEqual(["Prompt v2.4"]);
    expect(markers[0].events.map((e) => e.id)).toEqual([PROMPT_EVENT]);
    expect(allChanges(result).map((c) => c.id)).toEqual([
      PROMPT_EVENT,
      MODEL_EVENT,
    ]);
    renderMarkers(result);
    expect(
      screen.getByRole("button", { name: "All changes (2)" }),
    ).toBeInTheDocument();
  });

  it("dates a version shipped by a release from the release, as its dot does", () => {
    // The spans first show v2.4 at 00:00; its release was marked at 23:59.
    const base = explanation().result;
    const result = explanation({
      result: {
        events: base.events.map((event) =>
          event.id === PROMPT_EVENT
            ? {
                ...event,
                at: "2026-11-25T00:00:00+00:00",
                release: {
                  label: "Prompt v2.4",
                  at: "2026-11-24T23:59:00+00:00",
                },
              }
            : event,
        ),
      },
    }).result;
    const row = allChanges(result).find((c) => c.id === PROMPT_EVENT);
    expect(row.when).toBe("Nov 24, 23:59 UTC");
    expect(row.day).toBe("Nov 24");
    // Its dot's hover gives the same time as the list and its chip.
    const dot = changeMarkers(result, RANGE).find((m) =>
      m.events.some((e) => e.id === PROMPT_EVENT),
    );
    expect(dot.events.find((e) => e.id === PROMPT_EVENT).when).toBe(
      "Nov 24, 23:59 UTC",
    );
    // The project's list reads the change without its release: the run's
    // own copy dates it.
    const prompt = result.events.find((e) => e.id === PROMPT_EVENT);
    const listed = projectChanges(result, [{ ...prompt, release: null }]);
    expect(listed.find((c) => c.id === PROMPT_EVENT).day).toBe("Nov 24");
  });

  it("keeps a change's own time beside a release of another name", () => {
    // A release named otherwise is not this version shipping, as its chip
    // reads it (landedAt), so the list keeps the spans' time.
    const base = explanation().result;
    const result = explanation({
      result: {
        events: base.events.map((event) =>
          event.id === PROMPT_EVENT
            ? {
                ...event,
                at: "2026-11-25T00:00:00+00:00",
                release: {
                  label: "Agent 1.9",
                  at: "2026-11-24T20:00:00+00:00",
                },
              }
            : event,
        ),
      },
    }).result;
    const row = allChanges(result).find((c) => c.id === PROMPT_EVENT);
    expect(row.when).toBe("Nov 25, 00:00 UTC");
  });

  it("keeps a release of the same name days away", () => {
    const result = withEvents([
      release("agent:v2.4", "2026-11-20T09:00:00+00:00", "Prompt v2.4"),
    ]);
    expect(allChanges(result).map((c) => c.id)).toEqual([
      "agent:v2.4",
      PROMPT_EVENT,
      MODEL_EVENT,
    ]);
  });

  it("keeps a release the run measured, its label once on the dot", () => {
    const result = twice({
      waterfall: [
        { kind: "step", event_id: PROMPT_EVENT },
        { kind: "step", event_id: "agent:v2.4" },
      ],
    });
    const [dot] = changeMarkers(result, RANGE);
    expect(dot.label).toBe("Prompt v2.4");
    expect(dot.events.map((e) => e.id)).toEqual([PROMPT_EVENT, "agent:v2.4"]);
    expect(allChanges(result)).toHaveLength(3);
  });
});
