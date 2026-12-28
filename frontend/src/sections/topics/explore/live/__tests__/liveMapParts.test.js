import { describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { seriesColor } from "src/theme/data-colors";
import {
  FLAT,
  HOME,
  TILT_3D,
  blendCamera,
  focusCamera,
  makeProjection,
  semanticCloud,
  zoomAround,
  zoomCamera,
} from "../../conversationLayout";
import {
  colorOptions,
  groupColor,
  isolate,
  legendMarks,
  mapColors,
  mapScale,
  mixColor,
  pointValue,
  storyValue,
} from "../mapScale";
import { leadersCross, placeLabels } from "../mapLabels";
import { capNewHalos } from "../mapDisplay";
import { drawerMoves, reviewDecisions } from "../reviewDecisions";
import {
  DOUBLE_CLICK_MS,
  LATE_DOUBLE_MS,
  cardSpot,
  clickGate,
  dotLayers,
  flightTarget,
  floorFade,
  groupCount,
  labelCandidates,
  lateDouble,
  lobeRings,
  lowMatchIds,
  morphPoints,
  moveRings,
  tileDiscs,
  withoutIslands,
} from "../mapLayers";
import { mapGroupings } from "../liveModel";

const theme = createTheme({ palette: palette("light") });
const colors = mapColors(theme);

const cluster = (id, extra = {}) => ({
  id,
  topic_id: id,
  name: id,
  kind: "topic",
  color_index: 2,
  size: 100,
  prev_size: 80,
  outcome_mix: { resolved: 60, partial: 0, escalated: 10, unresolved: 30 },
  flags: {},
  lobes: [],
  ...extra,
});
const dot = (id, clusterId, extra = {}) => ({
  id,
  cluster_id: clusterId,
  x: 1,
  y: 2,
  z: 0,
  day: 1,
  outcome: "resolved",
  summary: `Summary ${id}`,
  sessions: 90,
  ...extra,
});
const payload = {
  layout_version: "v1",
  refreshed_at: "2026-12-15T02:00:00Z",
  meta: {
    lens: "want",
    days: ["2026-12-14", "2026-12-15"],
    sessions_per_point: 90,
    total: 12480,
    highlights: [{ id: "h", cluster_id: "refunds", label: "Refunds" }],
  },
  clusters: [
    cluster("refunds", {
      lobes: [{ id: "refunds:fail", name: "Prompt v2.4 part", size: 300 }],
    }),
    cluster("sug:1", { kind: "emerging", color_index: 1, since: "Dec 14" }),
    cluster("other", { kind: "other", color_index: 8, topic_id: null }),
  ],
  points: [
    dot("a", "refunds", { lobe_id: "refunds:fail", outcome: "unresolved" }),
    dot("b", "refunds", { placed: true }),
    dot("c", "sug:1"),
    dot("d", "other", { x: 4 }),
  ],
};

describe("live map model", () => {
  it("keeps the server's cluster facts and counts its colours from one", () => {
    const model = semanticCloud(payload, 2);
    const [refunds, suggestion, other] = model.groups;
    // data-2 on the server is the second palette colour, index 1.
    expect(refunds.index).toBe(1);
    expect(suggestion.index).toBe(0);
    expect(other.index).toBe(7);
    expect(refunds.topic).toMatchObject({
      size: 100,
      prevSize: 80,
      outcomeMix: { unresolved: 30 },
      lobes: [{ id: "refunds:fail" }],
    });
    expect(suggestion.topic.since).toBe("Dec 14");
    const [a, b] = refunds.points;
    expect(a).toMatchObject({ lobeId: "refunds:fail", sessions: 90 });
    expect(b.placed).toBe(true);
    expect(model.meta.sessions_per_point).toBe(90);
    expect(model.lens).toBe("want");
    expect(model.refreshedAt).toBe("2026-12-15T02:00:00Z");
  });

  it("names a dot by its own date, not the day of the 14 it falls in", () => {
    // The read ends at 02:00: day 1 (named Dec 15) holds a session that
    // started at 01:15 on Dec 16.
    const model = semanticCloud(
      {
        ...payload,
        points: [
          dot("a", "refunds", { date: "2026-12-16" }),
          dot("b", "refunds"),
        ],
      },
      2,
    );
    const [a, b] = model.groups[0].points;
    expect(a).toMatchObject({ day: "2026-12-15", date: "2026-12-16" });
    // An older read without dates keeps the day's name.
    expect(b.date).toBe("2026-12-15");
  });

  it("colours suggestions violet, Other grey and behaviours by region", () => {
    const { groups } = semanticCloud(payload, 2);
    expect(groupColor(groups[1], "want", theme)).toBe(colors.suggested);
    expect(groupColor(groups[2], "want", theme)).toBe(seriesColor(theme, 7));
    expect(groupColor(groups[0], "want", theme)).toBe(seriesColor(theme, 1));
    const did = {
      ...groups[0],
      topic: { ...groups[0].topic, region: "loops" },
    };
    expect(groupColor(did, "did", theme)).toBe(colors.region.loops);
    const feel = {
      ...groups[0],
      points: groups[0].points.map((p) => ({ ...p, feeling: "frustrated" })),
    };
    expect(groupColor(feel, "feel", theme)).toBe(colors.feeling.frustrated);
  });
});

describe("colour by", () => {
  const { groups } = semanticCloud(payload, 2);

  it("offers How they felt only on the feelings map, and Day", () => {
    expect(colorOptions("want", ["prompt_version"]).map((o) => o.id)).toEqual([
      "topic",
      "outcome",
      "attr",
      "day",
    ]);
    expect(colorOptions("feel").map((o) => o.id)).toContain("sentiment");
    expect(colorOptions("did")[0].label).toBe("Behaviour");
  });

  it("names outcomes in the project's words", () => {
    const meta = { outcome_labels: { unresolved: "Failed" } };
    const scale = mapScale({
      colorBy: "outcome",
      lens: "want",
      groups,
      theme,
      meta,
    });
    expect(scale.items.map((i) => i.label)).toContain("Failed");
    expect(scale.colorOf(groups[0].points[0])).toBe(colors.outcome.unresolved);
  });

  it("puts the story value first in orange against blue", () => {
    const points = Array.from({ length: 80 }, (_, i) => ({
      id: String(i),
      outcome: i < 40 && i % 2 ? "unresolved" : "resolved",
      attrs: { prompt_version: i < 40 ? "v2.4" : "v2.3" },
      sessions: 1,
    }));
    expect(storyValue(points, "prompt_version")).toBe("v2.4");
    const story = [{ ...groups[0], points }];
    const scale = mapScale({
      colorBy: "attr:prompt_version",
      lens: "want",
      groups: story,
      theme,
      meta: { story_key: "prompt_version" },
    });
    expect(scale.items[0]).toMatchObject({
      value: "v2.4",
      label: "Prompt v2.4",
      color: seriesColor(theme, 5),
    });
    expect(scale.items[1].color).toBe(seriesColor(theme, 1));
    expect(scale.describe(points[0])).toBe("Prompt v2.4");
  });

  it("names the coloured value on a dot's card, else the story one", () => {
    const point = { attrs: { prompt_version: "v2.4", model: "gpt" } };
    expect(pointValue(point, null, "prompt_version")).toBe("Prompt v2.4");
    const scale = mapScale({
      colorBy: "attr:model",
      lens: "want",
      groups,
      theme,
    });
    expect(pointValue(point, scale, "prompt_version")).toBe("gpt");
    expect(pointValue({ attrs: {} }, null, "prompt_version")).toBeNull();
  });

  it("splits numbers into quartiles and days into a ramp", () => {
    const { context, ramp } = colors;
    const points = Array.from({ length: 40 }, (_, i) => ({
      id: String(i),
      attrs: { cost: i },
      day: i < 20 ? "2026-12-14" : "2026-12-15",
    }));
    const numbers = mapScale({
      colorBy: "attr:cost",
      lens: "want",
      groups: [{ ...groups[0], points }],
      theme,
    });
    expect(numbers.items).toHaveLength(4);
    expect(numbers.valueOf(points[0])).toBe(0);
    expect(numbers.valueOf(points[39])).toBe(3);
    const days = mapScale({
      colorBy: "day",
      lens: "want",
      groups,
      theme,
      meta: payload.meta,
    });
    expect(days.kind).toBe("ramp");
    // The gradient's ends read as days.
    expect(days.ramp).toMatchObject({ first: "Dec 14", last: "Dec 15" });
    expect(days.colorOf(points[0])).toBe(context.toLowerCase());
    expect(mixColor(context, ramp, 0)).toBe(context.toLowerCase());
    expect(mixColor(context, ramp, 1)).toBe(ramp.toLowerCase());
  });

  it("isolates one legend item, adds with Shift and resets", () => {
    let shown = isolate(null, "resolved", false);
    expect([...shown]).toEqual(["resolved"]);
    shown = isolate(shown, "escalated", true);
    expect([...shown]).toEqual(["resolved", "escalated"]);
    shown = isolate(shown, "escalated", true);
    expect(isolate(shown, "resolved", false)).toBeNull();
  });

  it("lists Suggested, Other, Recent and Failing only when drawn", () => {
    const scale = mapScale({ colorBy: "topic", lens: "want", groups, theme });
    const ids = (showOther) =>
      legendMarks({ groups, lens: "want", scale, showOther, theme }).map(
        (m) => m.id,
      );
    expect(ids(true)).toEqual(["suggested", "other", "recent", "failing"]);
    expect(ids(false)).not.toContain("other");
    const marks = legendMarks({
      groups,
      lens: "want",
      scale,
      showOther: true,
      theme,
      unit: "runs",
    });
    const other = marks.find((m) => m.id === "other");
    expect(other.tip).toBe("Fits no group yet · 100 runs");
    const recent = marks.find((m) => m.id === "recent");
    expect(recent.tip).toContain("next to its group within about 15 minutes");
    // Compare's rings say what all sessions did beside the groups' changes.
    const before = (extra) =>
      legendMarks({
        groups,
        lens: "want",
        scale,
        theme,
        compare: true,
        ...extra,
      }).find((m) => m.id === "before").label;
    expect(before({ allChange: "all runs +65%" })).toBe(
      "Before · all runs +65%",
    );
    expect(before()).toBe("Before");
    const did = groups.map((g) => ({
      ...g,
      topic: { ...g.topic, region: "failed_quietly" },
    }));
    const regions = legendMarks({ groups: did, lens: "did", scale, theme });
    // Of whole groups: the map's answer counts sessions under those words.
    expect(regions[0]).toMatchObject({
      label: "Groups where many failed quietly",
    });
    expect(regions[0].tip).toContain("many sessions failed");
    expect(regions[0].tip).toContain("not all of them");
  });
});

describe("labels and marks", () => {
  const group = (id, x, y, extra = {}) => ({
    topic: { id, name: `Group ${id}`, kind: "topic", size: 100, ...extra },
    x,
    y,
    radius: 30,
    points: [{ id: `${id}1`, x, y, sessions: 50 }],
  });

  it("labels the biggest groups, suggestions always, all past 2.5×", () => {
    const groups = Array.from({ length: 22 }, (_, i) =>
      group(String(i), 40 * i, 200, { size: 1000 - i }),
    );
    groups.push(group("s", 100, 100, { kind: "emerging", size: 5 }));
    const base = { projected: groups, width: 900, height: 400, exact: true };
    const keys = labelCandidates(base).map((c) => c.key);
    expect(keys).toHaveLength(19);
    expect(keys).toContain("s");
    expect(keys).not.toContain("21");
    expect(labelCandidates({ ...base, zoom: 3 })).toHaveLength(23);
    expect(labelCandidates(base).find((c) => c.key === "0").count).toBe(1000);
  });

  it("never drops a capped group's label: it moves out past the crowd", () => {
    const groups = Array.from({ length: 20 }, (_, i) =>
      group(String(i), 40 * i, 200, { size: 1000 - i }),
    );
    const candidates = labelCandidates({
      projected: groups,
      width: 900,
      height: 400,
      exact: true,
    });
    const kept = candidates.filter((c) => c.keep).map((c) => c.key);
    expect(kept).toHaveLength(18);
    expect(kept).not.toContain("18");
    // Every clean spot sits on another group's dots.
    const crowd = [{ id: "z", x: 300, y: 200, r: 250 }];
    const label = (keep) => ({
      key: "a",
      owner: "a",
      x: 300,
      y: 200,
      r: 30,
      w: 80,
      h: 18,
      priority: 50,
      keep,
    });
    const dropped = placeLabels([label(false)], crowd, 600, 400, new Map());
    expect(dropped).toEqual([]);
    const [moved] = placeLabels([label(true)], crowd, 600, 400, new Map());
    expect(moved).toBeDefined();
    // Over the crowd, a leader says whose label it is.
    expect(moved.lead).toHaveLength(4);
    expect(moved.left).toBeGreaterThanOrEqual(4);
    expect(moved.left + moved.w).toBeLessThanOrEqual(596);
  });

  // QA: Shipping costs' label sat over six of Other's dots. With no clean
  // spot beside its halo, a label moves a little out on a short leader
  // before it covers another group's dots.
  it("moves a label out on a short leader before covering other dots", () => {
    const crowd = [];
    for (let r = 22; r <= 44; r += 4) {
      for (let a = 0; a < 360; a += 10) {
        const t = (a * Math.PI) / 180;
        crowd.push({
          x: 300 + r * Math.cos(t),
          y: 200 + r * Math.sin(t),
          owner: "other",
        });
      }
    }
    const candidate = {
      key: "ship",
      owner: "ship",
      x: 300,
      y: 200,
      r: 20,
      w: 60,
      h: 18,
      priority: 60,
    };
    const [label] = placeLabels([candidate], [], 600, 400, new Map(), crowd);
    const under = crowd.filter(
      (d) =>
        d.x > label.left &&
        d.x < label.left + 60 &&
        d.y > label.top &&
        d.y < label.top + 18,
    );
    expect(under.length).toBeLessThanOrEqual(2);
    expect(label.lead).toHaveLength(4);
  });

  // QA: an Ignore in the Review drawer reached the map only on its next
  // read. Each island takes the latest decision on its suggestion, made
  // anywhere, at once.
  it("draws the latest decision on each island, from the drawer too", () => {
    const island = (id, review) => ({
      topic: { id, kind: "emerging", emerging: { review_id: review } },
    });
    const groups = [
      island("sug:a", "ra"),
      island("sug:b", "rb"),
      island("sug:c", "rc"),
      island("sug:d", "rd"),
      { topic: { id: "t1", kind: "topic" } },
    ];
    const made = [
      { projectId: "p1", itemId: "ra", action: "ignore" },
      { projectId: "p1", itemId: "rb", action: "merge" },
      { projectId: "p1", itemId: "rc", action: "accept", topicId: "t9" },
      { projectId: "p1", itemId: "rd", action: "ignore" },
      { projectId: "p1", itemId: "rd", action: "reopen" },
      { projectId: "p2", itemId: "ra", action: "accept" },
    ];
    const out = reviewDecisions(made, groups, "p1");
    expect([...out.decided]).toEqual(["sug:a", "sug:b"]);
    expect([...out.merged]).toEqual(["sug:b"]);
    expect([...out.added]).toEqual([["sug:c", "t9"]]);
    expect([...out.reopened]).toEqual(["sug:d"]);
  });

  // SPEC-v9-map: after a merge the island's dots take the target's colour
  // and read "Moving into <topic>", from the Review drawer as from the map.
  it("draws a drawer's merge as moving into its topic", () => {
    const emerging = { review_id: "rb" };
    const refunds = { id: "t1", topic_id: "uuid-1", name: "Refunds" };
    const groups = [
      {
        topic: { id: "sug:b", kind: "emerging", emerging },
        points: [{ id: "d1" }, { id: "d2" }],
      },
      { topic: { ...refunds, kind: "topic" }, points: [{ id: "d3" }] },
    ];
    const made = [
      { projectId: "p1", itemId: "rb", action: "merge", into: "uuid-1" },
    ];
    const { mergedInto } = reviewDecisions(made, groups, "p1");
    expect([...mergedInto]).toEqual([["sug:b", "uuid-1"]]);
    const [move] = drawerMoves(groups, mergedInto);
    expect(move.into).toEqual({ id: "uuid-1", name: "Refunds" });
    expect([...move.ids]).toEqual(["d1", "d2"]);
    expect(move.island).toBe("sug:b");
    // The map's own move for that island wins; no target, no move.
    expect(drawerMoves(groups, mergedInto, [{ island: "sug:b" }])).toEqual([]);
    expect(drawerMoves(groups, new Map([["sug:b", "gone"]]))).toEqual([]);
  });

  // QA: Loyalty's callout leader crossed Cancel subscription's.
  it("never lets two leader lines cross", () => {
    expect(leadersCross([0, 0, 10, 10], [0, 10, 10, 0])).toBe(true);
    expect(leadersCross([0, 0, 10, 0], [0, 5, 10, 5])).toBe(false);
    expect(leadersCross([0, 0, 4, 4], [6, 6, 10, 0])).toBe(false);
  });

  it("keeps the Explore card to its six biggest groups and its callouts", () => {
    const groups = Array.from({ length: 12 }, (_, i) =>
      group(String(i), 40 * i, 200, { size: 1000 - i }),
    );
    groups.push(group("n", 300, 100, { size: 5, flags: { new: true } }));
    groups.push(group("s", 100, 100, { kind: "emerging", size: 5 }));
    const keys = labelCandidates({
      projected: groups,
      mode: "card",
      width: 600,
      height: 420,
      exact: true,
      highlights: new Set(["9"]),
    }).map((c) => c.key);
    expect(keys).toEqual(["0", "1", "2", "3", "4", "5", "s"]);
  });

  // map.js:979: the card's answer group counts inside its six names; Other
  // is ranked with the rest (mapdata.js:833), so it is named there only
  // when it is among the six biggest.
  it("names Other on the card only when it is among the six biggest", () => {
    const groups = Array.from({ length: 8 }, (_, i) =>
      group(String(i), 40 * i, 200, { size: 1000 - i }),
    );
    // Other is the sixth biggest: between groups 4 (996) and 5 (995).
    groups.push(group("other", 500, 100, { kind: "other", size: 995.5 }));
    const card = (extra = {}) =>
      labelCandidates({
        projected: groups,
        mode: "card",
        width: 600,
        height: 420,
        exact: true,
        ...extra,
      }).map((c) => c.key);
    expect(card()).toEqual(["0", "1", "2", "3", "4", "other"]);
    // An answer group outside the six takes Other's place.
    expect(card({ answerId: "7" })).toEqual(["0", "1", "2", "3", "4", "7"]);
  });

  it("counts the card's answer group inside its six names", () => {
    const groups = Array.from({ length: 12 }, (_, i) =>
      group(String(i), 40 * i, 200, { size: 1000 - i }),
    );
    groups.push(group("other", 500, 100, { kind: "other", size: 900 }));
    groups.push(group("s", 100, 100, { kind: "emerging", size: 5 }));
    const keys = labelCandidates({
      projected: groups,
      mode: "card",
      width: 600,
      height: 420,
      exact: true,
      answerId: "9",
    }).map((c) => c.key);
    expect(keys).toEqual(["0", "1", "2", "3", "4", "9", "s"]);
    // On the full map Other keeps its name.
    const full = labelCandidates({
      projected: groups,
      width: 600,
      height: 420,
      exact: true,
    }).map((c) => c.key);
    expect(full).toContain("other");
  });

  it("names a feeling's biggest requests once zoomed in", () => {
    const feeling = {
      ...group("f", 300, 200, {
        size: 1000,
        parts: [{ id: "f:want:r", topic_id: "r", name: "Refunds", share: 0.4 }],
      }),
      points: [0, 1, 2, 3].map((i) => ({
        id: `p${i}`,
        x: 300 + i,
        y: 200,
        links: { want: "r" },
      })),
    };
    const base = { projected: [feeling], width: 900, height: 400 };
    const names = (zoom) =>
      labelCandidates({ ...base, zoom }).map((c) => c.name);
    expect(names(1)).not.toContain("Refunds");
    const part = labelCandidates({ ...base, zoom: 3 }).find(
      (c) => c.name === "Refunds",
    );
    expect(part).toMatchObject({ count: 400, x: 301.5, kind: "sub" });
  });

  // QA: zoomed into Confused, Cancel subscription (one of its three biggest
  // requests, and also a failing part) had no label: the part's ring and
  // the feeling's own halo blocked it.
  it("names all three of a feeling's requests, over its own rings", () => {
    const asks = [
      ["r", "Track an order", 200],
      ["c", "Cancel subscription", 300],
      ["h", "Talk to a human", 400],
    ];
    const feeling = {
      ...group("f", 300, 200, {
        size: 1000,
        parts: asks.map(([id, name]) => ({
          id: `f:want:${id}`,
          topic_id: id,
          name,
          share: 0.1,
        })),
      }),
      radius: 180,
      points: asks.flatMap(([id, , x]) =>
        [0, 1, 2, 3].map((i) => ({
          id: `${id}${i}`,
          x: x + i,
          y: 200,
          links: { want: id },
        })),
      ),
    };
    const candidates = labelCandidates({
      projected: [feeling],
      width: 900,
      height: 400,
      zoom: 3,
    }).filter((c) => c.kind === "sub");
    expect(candidates).toHaveLength(3);
    expect(candidates.every((c) => c.owner === "f" && c.keep)).toBe(true);
    const obstacles = [
      { id: "f", x: 300, y: 200, r: 180 },
      { id: "lobe:f:fail", owner: "f", x: 301.5, y: 200, r: 40, ring: true },
    ];
    const shown = placeLabels(candidates, obstacles, 900, 400, new Map());
    expect(shown.map((l) => l.name).sort()).toEqual([
      "Cancel subscription",
      "Talk to a human",
      "Track an order",
    ]);
  });

  it("keeps labels in the frame, apart, and on the side they had", () => {
    const groups = [group("a", 200, 200), group("b", 260, 200)];
    const candidates = labelCandidates({
      projected: groups,
      width: 600,
      height: 400,
      exact: true,
    });
    const obstacles = groups.map((g) => ({
      id: g.topic.id,
      x: g.x,
      y: g.y,
      r: g.radius,
    }));
    const memo = new Map();
    const placed = placeLabels(candidates, obstacles, 600, 400, memo);
    expect(placed).toHaveLength(2);
    const [one, two] = placed;
    const overlap =
      one.left < two.left + two.w &&
      one.left + one.w > two.left &&
      one.top < two.top + two.h &&
      one.top + one.h > two.top;
    expect(overlap).toBe(false);
    for (const label of placed) {
      expect(label.left).toBeGreaterThanOrEqual(4);
      expect(label.left + label.w).toBeLessThanOrEqual(596);
    }
    const again = placeLabels(candidates, obstacles, 600, 400, memo);
    expect(again.map((l) => [l.left, l.top])).toEqual(
      placed.map((l) => [l.left, l.top]),
    );
  });

  // A filter changes counts and rings, not where the groups sit: a label
  // keeps its side while it clashes with no other label.
  it("keeps a label's side when a filter changes what it says", () => {
    const label = (w) => ({
      key: "a",
      owner: "a",
      x: 300,
      y: 200,
      r: 30,
      w,
      h: 18,
      priority: 50,
      remember: true,
    });
    const memo = new Map([["a", 2]]);
    // A ring a filter drew just below: the remembered side (below) is no
    // longer clean, but nothing else is there.
    const ring = [
      { id: "lobe:x", owner: "b", x: 300, y: 262, r: 14, ring: true },
    ];
    const [below] = placeLabels([label(120)], ring, 600, 400, memo);
    expect(below.top).toBeGreaterThan(200);
    expect(memo.get("a")).toBe(2);
    // Another label on that side: it moves for now, and its side is kept.
    const other = { ...label(120), key: "b", owner: "b", y: 279, priority: 90 };
    const placed = placeLabels([label(120), other], [], 600, 400, memo);
    const a = placed.find((item) => item.key === "a");
    expect(a.top).toBeLessThan(200);
    expect(memo.get("a")).toBe(2);
  });

  // A label never sits over another group's dots (Other's too), however
  // free the spot is of halos.
  it("keeps a label off other groups' dots", () => {
    const label = {
      key: "a",
      owner: "a",
      x: 300,
      y: 200,
      r: 30,
      w: 80,
      h: 18,
      priority: 50,
      remember: true,
    };
    const clean = placeLabels([label], [], 600, 400, new Map());
    expect(clean[0].top).toBeLessThan(200);
    // Other's dots right above the group: the label goes elsewhere.
    const dots = Array.from({ length: 12 }, (_, i) => ({
      x: 270 + i * 5,
      y: 155,
      owner: "other",
    }));
    const [moved] = placeLabels([label], [], 600, 400, new Map(), dots);
    expect(moved.top).toBeGreaterThan(150);
    expect(moved.left === clean[0].left && moved.top === clean[0].top).toBe(
      false,
    );
  });

  // A group's own dots never block its labels (its parts' and subtopics'
  // too), and a label every spot of which is on others' dots still shows.
  it("never lets a group's own dots or a crowd of others' drop a label", () => {
    const group = { topic: { id: "feel" } };
    const own = Array.from({ length: 40 }, (_, i) => ({
      x: 280 + (i % 10) * 4,
      y: 190 + Math.floor(i / 10) * 4,
      owner: "feel",
    }));
    const part = {
      key: "part:feel:r",
      owner: "part:feel:r",
      kind: "sub",
      group,
      x: 300,
      y: 200,
      r: 6,
      w: 70,
      h: 18,
      priority: 55,
    };
    expect(placeLabels([part], [], 600, 400, new Map(), own)).toHaveLength(1);
    // A callout ringed by Other's dots on every side.
    const crowd = [];
    for (let x = 200; x <= 400; x += 4)
      for (let y = 120; y <= 280; y += 4) crowd.push({ x, y, owner: "other" });
    const callout = {
      key: "sug:1",
      owner: "sug:1",
      kind: "emerging",
      group: { topic: { id: "sug:1" } },
      x: 300,
      y: 200,
      r: 12,
      w: 90,
      h: 20,
      priority: 80,
    };
    const shown = placeLabels([callout], [], 600, 400, new Map(), crowd);
    expect(shown).toHaveLength(1);
  });

  it("rings a part spread through its group dot by dot, not as a circle", () => {
    // Ten dots of the part strewn across a group of radius 50.
    const points = Array.from({ length: 10 }, (_, i) => ({
      id: String(i),
      x: 100 + 45 * Math.cos(i),
      y: 100 + 45 * Math.sin(i),
      lobeId: "spread",
    }));
    const group = {
      topic: { id: "t", lobes: [{ id: "spread", name: "Spread" }] },
      points,
      radius: 50,
    };
    const [ring] = lobeRings(group);
    expect(ring.scattered).toBe(true);
    expect(ring.members).toHaveLength(10);
    // Small, so its label sits at the dots' middle and blocks no other.
    expect(ring.r).toBe(8);
    // Bunched in one corner, the same part is one ring.
    const bunched = points.map((p, i) => ({ ...p, x: 130 + i, y: 130 }));
    const [one] = lobeRings({ ...group, points: bunched });
    expect(one.scattered).toBeUndefined();
    expect(one.r).toBeLessThan(35);
    // With the map's own radii, they decide, whatever the camera draws: a
    // part 0.66 of its group keeps one ring, one 0.84 is ringed dot by dot.
    const sized = (radius) => ({
      ...group,
      topic: {
        id: "t",
        worldRadius: 0.61,
        lobes: [{ id: "spread", name: "Spread", radius }],
      },
    });
    expect(lobeRings(sized(0.4))[0].scattered).toBeUndefined();
    expect(lobeRings(sized(0.51))[0].scattered).toBe(true);
  });

  it("rings a small, widely spread part dot by dot", () => {
    // 75 of a group's 1,323 (6%), its ring 0.7 of the group's: one ring
    // that size would read as the group's own outline.
    const points = Array.from({ length: 10 }, (_, i) => ({
      id: String(i),
      x: 100 + 30 * Math.cos(i),
      y: 100 + 30 * Math.sin(i),
      lobeId: "few",
    }));
    const group = (size, radius) => ({
      topic: {
        id: "t",
        size: 1323,
        worldRadius: 3.086,
        lobes: [{ id: "few", name: "Stopped halfway", size, radius }],
      },
      points,
      radius: 50,
    });
    expect(lobeRings(group(75, 2.152))[0].scattered).toBe(true);
    // The same ring round a third of the group stays one ring.
    expect(lobeRings(group(450, 2.152))[0].scattered).toBeUndefined();
    // A small part bunched in a small ring stays one ring.
    expect(lobeRings(group(75, 1.0))[0].scattered).toBeUndefined();
  });

  it("rings a failing part on its dots and counts exact sizes", () => {
    const points = [0, 1, 2, 3].map((i) => ({
      id: String(i),
      x: 100 + i,
      y: 100,
      lobeId: "fail",
      sessions: 2,
    }));
    const failing = {
      topic: { id: "t", lobes: [{ id: "fail", name: "Fail" }], size: 7 },
      points,
    };
    const [ring] = lobeRings(failing);
    expect(ring).toMatchObject({ x: 102, y: 100, dots: 4 });
    expect(groupCount(failing, true)).toBe(7);
    expect(groupCount(failing, false)).toBe(8);
  });

  it("rings a merged suggestion's dots until the sort run moves them", () => {
    const points = [
      { id: "a", x: 10, y: 10 },
      { id: "b", x: 30, y: 10 },
      { id: "c", x: 500, y: 500 },
    ];
    const into = { id: "promo", name: "Promo code" };
    const moves = [{ ids: new Set(["a", "b"]), into }];
    const [ring] = moveRings([{ points }], moves);
    expect(ring).toMatchObject({ x: 20, y: 10, r: 16, into });
    expect(moveRings([{ points }], [])).toEqual([]);
  });

  // A few loose dots never stretch a merge's ring over the map: it holds
  // the dots' core, at most half again the group's halo.
  it("sizes a move's ring from its dots' core, within the group's halo", () => {
    const core = Array.from({ length: 9 }, (_, i) => ({
      id: `d${i}`,
      x: 100 + (i % 3) * 4,
      y: 100 + Math.floor(i / 3) * 4,
    }));
    const points = [...core, { id: "loose", x: 400, y: 100 }];
    const into = { id: "reschedule", name: "Reschedule" };
    const moves = [{ ids: new Set(points.map((p) => p.id)), into }];
    const [ring] = moveRings([{ points, radius: 12 }], moves);
    expect(ring.r).toBeLessThanOrEqual(12 * 1.5 + 6);
    const [wide] = moveRings([{ points, radius: 500 }], moves);
    // Without a halo to bound it, the core still leaves the loose dot out.
    expect(wide.r).toBeLessThan(400 - 100);
  });

  // SPEC-v9-map §6: a suggestion merged or ignored here stops being an
  // island at once; its dots stay, as Other.
  it("draws a suggestion decided on the map as Other at once", () => {
    const island = { topic: { id: "sug:r1", kind: "emerging", emerging: {} } };
    const topic = { topic: { id: "t1", kind: "topic" } };
    const groups = [island, topic];
    expect(withoutIslands(groups, new Set())).toBe(groups);
    const [plain, kept] = withoutIslands(groups, new Set(["sug:r1", "t1"]));
    // No Other drawn: the island reads as Other, under that name.
    expect(plain.topic).toEqual({
      id: "sug:r1",
      kind: "other",
      name: "Other",
      words: null,
      emerging: null,
    });
    expect(kept).toBe(topic);
    // With Other drawn, its dots join Other's and the island goes.
    const other = { topic: { id: "other", kind: "other" }, points: [] };
    const named = {
      topic: { id: "sug:r1", kind: "emerging", name: "Price match" },
      points: [{ id: "d1" }, { id: "d2" }],
    };
    const after = withoutIslands([named, topic, other], new Set(["sug:r1"]));
    expect(after.map((g) => g.topic.id)).toEqual(["t1", "other"]);
    expect(after[1].points.map((p) => p.id)).toEqual(["d1", "d2"]);
    expect(after[1].points[0].source).toBe(other.topic);
  });

  // A topic sorted in since the nightly layout keeps its dots where they
  // were drawn: its halo follows its size on the other groups' scale, not
  // its scattered dots (QA: Price match request's r45 halo over 12 dots).
  it("sizes a new topic's halo from its size, not its dots' spread", () => {
    const g = (id, size, radius, flags = {}) => ({
      topic: { id, kind: "topic", size, flags },
      radius,
    });
    const late = { new: true, since_layout: true };
    const groups = [
      g("a", 10000, 30),
      g("b", 2500, 15),
      g("c", 400, 6),
      g("new", 400, 45, late),
      g("tight", 400, 5, late),
      // First seen this week but drawn by the layout: its own halo.
      g("drawn", 400, 45, { new: true }),
    ];
    const [, , , spread, tight, drawn] = capNewHalos(groups);
    // The others draw 0.3 px per √session: 400 sessions get 6 px, so at
    // most 1.25 × 6, and never under the 11 px floor.
    expect(spread.radius).toBe(11);
    expect(tight).toBe(groups[4]);
    expect(drawn).toBe(groups[5]);
    expect(capNewHalos(groups)[0]).toBe(groups[0]);
  });

  // A double-click on a group's dots flies in to it: the first click is
  // held, so it never opens the dot's drawer or pans the map first.
  it("holds a click until no second one comes", () => {
    vi.useFakeTimers();
    try {
      const gate = clickGate(DOUBLE_CLICK_MS);
      const run = vi.fn();
      gate.click(run);
      vi.advanceTimersByTime(DOUBLE_CLICK_MS - 1);
      expect(run).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(run).toHaveBeenCalledTimes(1);
      // Two clicks then a double-click: neither click runs.
      const first = vi.fn();
      gate.click(first);
      gate.click(first);
      gate.double();
      vi.advanceTimersByTime(DOUBLE_CLICK_MS * 2);
      expect(first).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  // QA: with 300-450 ms between the clicks (still a double-click to the
  // system) the held click had already opened the dot's drawer, and the
  // second click landed there with no fly-in.
  it("takes a slower double-click on the opened drawer as a double-click", () => {
    const opened = 10_000;
    const late = (gap, detail = 2) =>
      lateDouble({ detail }, opened, opened + gap);
    expect(late(100)).toBe(true);
    expect(late(LATE_DOUBLE_MS)).toBe(true);
    // A single click, or a double-click long after the drawer opened, is
    // the drawer's own.
    expect(late(100, 1)).toBe(false);
    expect(late(LATE_DOUBLE_MS + 1)).toBe(false);
    expect(lateDouble({ detail: 2 }, undefined, opened)).toBe(false);
  });

  // map.js:929: a label dims when its group matches a filter far less than
  // the map as a whole, so a filter matching a part of every group dims
  // none (the design's map-with-filter keeps labels at full strength).
  it("dims a label only when its group matches far less than the map", () => {
    const dots = (n, look) =>
      Array.from({ length: n }, (_, i) => ({ id: `${look}${i}`, look }));
    const group = (id, hit, faded) => ({
      topic: { id, kind: "topic" },
      points: dots(hit, "shown"),
      extra: dots(faded, "faded"),
      match: hit / (hit + faded),
    });
    // Every group matches about 14%, as a Model filter does: none dims.
    const even = [group("a", 14, 86), group("b", 7, 43), group("c", 3, 17)];
    expect(lowMatchIds(even).size).toBe(0);
    // One matches 2% against about 50% overall, one none: those two dim.
    const uneven = [
      group("a", 50, 50),
      group("b", 2, 98),
      { ...group("c", 0, 10), points: dots(10, "faded"), extra: [], match: 0 },
    ];
    expect([...lowMatchIds(uneven)]).toEqual(["b", "c"]);
    // No filter: nothing dims.
    expect(lowMatchIds([group("a", 5, 0)]).size).toBe(0);
  });

  // An ignored island's sessions stay under Other: its label counts them
  // as its dots do. A merged one's go to the target instead.
  it("adds an ignored island's sessions to Other's count, not a merged one's", () => {
    const other = {
      topic: { id: "other", kind: "other", size: 1120 },
      points: [{ id: "o1" }],
    };
    const island = (id, size) => ({
      topic: { id, kind: "emerging", name: id, size },
      points: [{ id: `${id}-d` }],
    });
    const ignored = withoutIslands(
      [island("sug:a", 410), other],
      new Set(["sug:a"]),
    );
    expect(ignored[0].topic.size).toBe(1530);
    expect(ignored[0].points).toHaveLength(2);
    const merged = withoutIslands(
      [island("sug:a", 410), island("sug:b", 258), other],
      new Set(["sug:a", "sug:b"]),
      new Set(["sug:b"]),
    );
    expect(merged[0].topic.size).toBe(1530);
    expect(merged[0].points).toHaveLength(3);
  });

  it("draws recent dots hollow and keeps cards clear of the label", () => {
    const layers = dotLayers(
      [
        { id: "a", x: 1, y: 1 },
        { id: "b", x: 2, y: 2, placed: true },
      ],
      () => colors.other,
      4,
    );
    expect(layers.map((l) => l.hollow)).toEqual([false, true]);
    const spot = cardSpot(
      { x: 300, y: 200 },
      [200, 100],
      { width: 800, height: 400 },
      [300, 200, 520, 260],
    );
    expect(spot).toEqual({ left: 86, top: 214 });
  });
});

describe("camera", () => {
  it("opens tilted 35° and flattens to 2D", () => {
    expect(HOME.tilt).toBeCloseTo(TILT_3D);
    expect(FLAT.tilt).toBe(0);
    expect(TILT_3D).toBeCloseTo((35 * Math.PI) / 180);
  });

  it("zooms toward the cursor between 0.6× and 10×", () => {
    const project = makeProjection(HOME, 800, 400, true);
    const at = project(50, 30);
    const offset = { x: at.x - 400, y: at.y - 200 };
    const zoomed = zoomAround(HOME, 2, offset);
    const after = makeProjection(zoomed, 800, 400, true)(50, 30);
    expect(after.x).toBeCloseTo(at.x);
    expect(after.y).toBeCloseTo(at.y);
    expect(zoomCamera(HOME, 100).zoom).toBe(10);
    expect(zoomCamera(HOME, 0.01).zoom).toBe(0.6);
  });

  it("flies the short way round and centres a group", () => {
    const from = { ...HOME, yaw: 3 };
    const to = { ...HOME, yaw: -3 };
    expect(blendCamera(from, to, 0).yaw).toBe(3);
    expect(blendCamera(from, to, 1).yaw).toBeCloseTo(2 * Math.PI - 3);
    const at = makeProjection(HOME, 800, 400, true)(120, 60);
    const target = { x: at.x, y: at.y, radius: 20 };
    const centred = focusCamera(HOME, target, 800, 400);
    // The group is now in the middle of the view, and larger.
    const now = makeProjection(centred, 800, 400, true)(120, 60);
    expect(now.x).toBeCloseTo(400);
    expect(now.y).toBeCloseTo(200);
    expect(centred.zoom).toBeGreaterThan(1);
  });

  it("flies to where three in four of the dots are, not to the halo", () => {
    // Twelve dots 100 px apart, whose halo is drawn at most 74 px wide.
    const points = Array.from({ length: 12 }, (_, i) => ({
      x: 100 * i,
      y: 50,
      lobeId: i >= 8 ? "fail" : null,
    }));
    const group = { x: 550, y: 50, radius: 74, points, rings: [] };
    expect(flightTarget(group)).toEqual({
      x: 600,
      y: 50,
      radius: 408,
      share: 0.42,
    });
    // The room round them grows with the map: the same flight at any zoom.
    expect(flightTarget(group, null, 3).radius).toBe(424);
    // A failing part of its own is seen alone; one spread through its group
    // with the whole group.
    const ring = { lobe: { id: "fail" }, x: 1000, y: 50, r: 154 };
    const alone = flightTarget({ ...group, rings: [ring] }, "fail");
    expect(alone).toEqual({ x: 1000, y: 50, radius: 108, share: 0.3 });
    const loose = { ...ring, r: 8, scattered: true };
    const both = flightTarget({ ...group, rings: [loose] }, "fail");
    expect(both).toEqual({ x: 1000, y: 50, radius: 708, share: 0.42 });
  });
});

it("draws the Map tile from the map's own groups", () => {
  const discs = tileDiscs([
    { id: "a", kind: "topic", size: 400, centroid: [-5, 5, 0], lobes: [{}] },
    { id: "b", kind: "topic", size: 100, centroid: [5, -5, 0], lobes: [] },
    { id: "s", kind: "emerging", size: 50, centroid: [0, 0, 0] },
    { id: "other", kind: "other", size: 900, centroid: [0, 0, 0] },
  ]);
  expect(discs.map((d) => d.id)).toEqual(["a", "b", "s"]);
  expect(discs[0]).toMatchObject({ x: 7, y: 7, r: 7, failing: true });
  expect(discs[1]).toMatchObject({ x: 113, y: 41, failing: false });
  expect(discs[2].suggested).toBe(true);
  expect(tileDiscs([])).toEqual([]);
});

it("offers What the AI did on the map, with what each grouping holds", () => {
  const config = {
    unit_label: { one: "run", many: "runs" },
    lenses: [{ id: "want" }, { id: "did", map_only: true }],
  };
  const groupings = mapGroupings(
    [
      { id: "want", label: "What users want" },
      { id: "feel", label: "How users feel" },
    ],
    config,
  );
  expect(groupings.map((g) => g.id)).toEqual(["want", "feel", "did"]);
  expect(groupings[0].detail).toBe(
    "Groups every run by what the user came to do",
  );
  // The map draws only those whose user showed a feeling.
  expect(groupings[1].detail).toBe(
    "Groups runs by the feeling the user showed; runs with none are left out",
  );
  expect(groupings[2]).toMatchObject({
    label: "What the AI did",
    count: "Map only",
    detail: "The agent’s own steps, grouped by behaviour",
  });
});

describe("moving between views", () => {
  it("fades the floor grid out as the view flattens", () => {
    expect(floorFade(TILT_3D)).toBeCloseTo(0.55);
    expect(floorFade(TILT_3D, "dark")).toBeCloseTo(0.3);
    expect(floorFade(TILT_3D / 2)).toBeCloseTo(0.275);
    expect(floorFade(0)).toBe(0);
  });

  it("flies kept dots to their new group and fades new ones in", () => {
    const origins = new Map([["a", { id: "a", x: 0, y: 0 }]]);
    const next = [
      {
        topic: { id: "g" },
        points: [
          { id: "a", x: 100, y: 50 },
          { id: "n", x: 10, y: 10 },
        ],
      },
    ];
    const [half] = morphPoints(next, origins, 0.5);
    expect(half.points[0]).toMatchObject({ x: 50, y: 25 });
    expect(half.points[0].entering).toBeUndefined();
    expect(half.points[1]).toMatchObject({ x: 10, entering: true });
    const [done] = morphPoints(next, origins, 1);
    expect(done.points[0]).toMatchObject({ x: 100, y: 50 });
  });
});

describe("suggested, sorting and failing groups", () => {
  const at = (id, extra) => ({
    topic: { id, name: id, kind: "topic", size: 500, flags: {}, ...extra },
    x: 300,
    y: 200,
    radius: 30,
    points: [{ id: `${id}-1`, x: 300, y: 200 }],
  });

  it("labels a topic still sorting and a whole failing group", () => {
    const sorting = at("Price match", { kind: "added" });
    const whole = at("Spanish calls", {
      lobes: [{ id: "w", name: "Spanish", whole: true, whole_share: 0.99 }],
    });
    const base = { width: 900, height: 400, exact: true, showLobes: true };
    const [added] = labelCandidates({ ...base, projected: [sorting] });
    expect(added).toMatchObject({ kind: "added", ring: true });
    const [failing] = labelCandidates({ ...base, projected: [whole] });
    expect(failing.whole).toMatchObject({ name: "Spanish" });
    // Its whole-group outline is not a separate ring.
    expect(lobeRings(whole)).toEqual([]);
  });
});
