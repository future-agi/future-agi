import { describe, expect, it } from "vitest";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import {
  layoutClusters,
  makeProjection,
  projectGroup,
  semanticCloud,
} from "../../conversationLayout";
import { displayGroup } from "../mapDisplay";
import {
  carryLabels,
  isWordList,
  labelWidth,
  leadersCross,
  placeLabels,
} from "../mapLabels";
import {
  failedWords,
  groupName,
  labelCandidates,
  lobeRings,
  withAdded,
  withoutIslands,
} from "../mapLayers";
import { mapColors, mapScale } from "../mapScale";

const theme = createTheme({ palette: palette("light") });
const colors = mapColors(theme);

// How far the line's start and its end are from a point and from a label's box.
const from = (label, x, y) => Math.hypot(label.lead[0] - x, label.lead[1] - y);
const onEdge = ({ left, top, w, h, lead: [, , x, y] }) =>
  x >= left - 0.5 &&
  x <= left + w + 0.5 &&
  y >= top - 0.5 &&
  y <= top + h + 0.5;

describe("what the colours of the map say", () => {
  const point = (id, clusterId, extra = {}) => ({
    id,
    cluster_id: clusterId,
    x: 1,
    y: 2,
    z: 0,
    day: 1,
    outcome: "resolved",
    ...extra,
  });
  const cloud = (points, clusters, meta = {}) =>
    semanticCloud(
      {
        meta: { days: ["2026-12-14", "2026-12-15"], ...meta },
        points,
        clusters,
      },
      2,
    );
  const scaleOf = (model, colorBy, extra = {}) =>
    mapScale({
      colorBy,
      lens: "want",
      groups: model.groups,
      theme,
      meta: model.meta,
      ...extra,
    });

  // 113 of 650 dots were grey, and nothing said why.
  it("names the grey of a session whose end could not be told", () => {
    const clusters = [{ id: "a", kind: "topic", name: "A" }];
    const meta = { outcome_labels: { unclear: "Can't tell" } };
    const told = cloud([point("1", "a")], clusters, meta);
    expect(scaleOf(told, "outcome").items).toHaveLength(4);
    const untold = cloud(
      [point("1", "a"), point("2", "a", { outcome: "unclear" })],
      clusters,
      meta,
    );
    const scale = scaleOf(untold, "outcome");
    expect(scale.items.at(-1)).toMatchObject({
      value: "unclear",
      label: "Can't tell",
      color: scale.colorOf({ outcome: "unclear" }),
      tip: "The reading could not tell how it ended",
    });
  });

  it("keeps the groups' own colours out of any other colouring", () => {
    const model = cloud(
      [point("1", "a"), point("2", "s")],
      [
        { id: "a", kind: "topic", name: "A", color_index: 3 },
        { id: "s", kind: "emerging", name: "S", color_index: 1 },
      ],
    );
    const [a, s] = model.groups;
    expect(scaleOf(model, "topic").groupColor(a)).not.toBe(colors.other);
    for (const colorBy of ["outcome", "day", "attr:plan"]) {
      const scale = scaleOf(model, colorBy);
      expect(scale.groupColor(a)).toBe(colors.other);
      expect(scale.groupColor(s)).toBe(colors.suggested);
    }
  });

  it("names a topic page's subtopics by their colours, each to show alone", () => {
    const names = ["one", "two", "three", "four", "five", "six", "seven"];
    const model = cloud(
      [
        // The first has the most dots, the last the fewest.
        ...names.flatMap((id, i) =>
          Array.from({ length: 8 - i }, (_, n) =>
            point(`${id}${n}`, "a", { sub_topic_id: id }),
          ),
        ),
        point("near", "b"),
      ],
      [
        {
          id: "a",
          kind: "topic",
          name: "A",
          subtopics: names.map((id) => ({
            id,
            name: `Sub ${id}`,
            sessions: 9,
          })),
        },
        { id: "b", kind: "topic", name: "B" },
      ],
    );
    const scale = scaleOf(model, "subtopic", { focus: "a" });
    expect(scale.items.map((item) => item.label)).toEqual([
      "Sub one",
      "Sub two",
      "Sub three",
      "Sub four",
      "Sub five",
      "Sub six",
      "Other",
    ]);
    const [own, near] = model.groups;
    for (const p of own.points) {
      const item = scale.items.find((i) => i.value === scale.valueOf(p));
      expect(item.color).toBe(scale.colorOf(p, own));
    }
    expect(scale.valueOf(near.points[0])).toBeNull();
  });

  // A group painted red for its quiet failures said "5% failed".
  it("says what failed quietly beside what ended unresolved", () => {
    const mix = { resolved: 40, partial: 55, escalated: 3, unresolved: 2 };
    const topic = { size: 100, outcomeMix: mix };
    expect(failedWords(topic)).toBe("5% failed");
    expect(failedWords({ ...topic, quiet: 0 })).toBe("5% failed");
    expect(failedWords({ ...topic, quiet: 57 }, { unresolved: "Lost" })).toBe(
      "57% failed quietly · 2% lost",
    );
    expect(failedWords({ size: 100, outcomeMix: null })).toBe("");
  });

  it("calls a suggestion named only by its words a new group", () => {
    expect(isWordList("method · cybercrime · making")).toBe(true);
    expect(isWordList("Refunds · late")).toBe(false);
    expect(isWordList("gift cards")).toBe(false);
    const model = cloud(
      [point("1", "s"), point("2", "n"), point("3", "t")],
      [
        { id: "s", kind: "emerging", name: "method · making" },
        { id: "n", kind: "emerging", name: "Gift cards" },
        // A topic keeps the name it has.
        { id: "t", kind: "topic", name: "refund · status" },
      ],
    );
    expect(model.groups.map((g) => groupName(g.topic))).toEqual([
      "New group",
      "Gift cards",
      "refund · status",
    ]);
    expect(model.groups[0].topic.words).toBe("method · making");
  });

  it("calls it by its own name once it is a topic, and Other once ignored", () => {
    const { groups } = cloud(
      [point("1", "s")],
      [{ id: "s", kind: "emerging", name: "method · making" }],
    );
    const labelOf = ([group]) => [groupName(group.topic), group.topic.words];
    const added = new Map([["s", "t1"]]);
    expect(labelOf(withAdded(groups, added))).toEqual([
      "method · making",
      null,
    ]);
    // Renamed since, it reads its new name.
    const [group] = groups;
    const topic = { ...group.topic, name: "Security questions" };
    expect(labelOf(withAdded([{ ...group, topic }], added))).toEqual([
      "Security questions",
      null,
    ]);
    // No Other is drawn for its dots to join.
    expect(labelOf(withoutIslands(groups, new Set(["s"])))).toEqual([
      "Other",
      null,
    ]);
  });
});

describe("a group's halo", () => {
  // Zoomed in, 22 of a group's 91 dots were inside its circle.
  it("holds three in four of its dots at every zoom", () => {
    const at = (zoom) => {
      const points = Array.from({ length: 80 }, (_, i) => ({
        id: String(i),
        x: 500 + Math.cos(i) * (i / 2) * zoom,
        y: 300 + Math.sin(i) * (i / 2) * zoom,
      }));
      const group = { spatial: true, topic: { id: "a" }, points };
      const shown = displayGroup(group, false, zoom);
      const inside = points.filter(
        (p) => Math.hypot(p.x - shown.x, p.y - shown.y) <= shown.radius,
      );
      return { radius: shown.radius, share: inside.length / points.length };
    };
    for (const zoom of [1, 2, 6, 10])
      expect(at(zoom).share).toBeGreaterThanOrEqual(0.75);
    // Unzoomed, a loose group still doesn't cover the map.
    const loose = Array.from({ length: 9 }, (_, i) => ({
      id: String(i),
      x: i * 100,
      y: 0,
    }));
    const wide = { spatial: true, topic: { id: "a" }, points: loose };
    expect(displayGroup(wide, false).radius).toBe(74);
  });
});

describe("a topic page's map", () => {
  it("is laid out for the topic's own dots, its neighbours off the edge", () => {
    const dots = (id, x, spread) =>
      Array.from({ length: 5 }, (_, i) => ({
        id: `${id}${i}`,
        x: x + (i - 2) * spread,
        y: (i - 2) * spread,
        z: 0,
      }));
    const groups = [
      { spatial: true, topic: { id: "own" }, points: dots("own", 0, 1) },
      { spatial: true, topic: { id: "near" }, points: dots("near", 20, 1) },
    ];
    const project = makeProjection(
      { yaw: 0, tilt: 0, zoom: 1, left: 0, top: 0 },
      1200,
      440,
      true,
    );
    const height = (focus) => {
      const [own] = layoutClusters(groups, 1200, 440, focus);
      const ys = projectGroup(own, project).points.map((p) => p.y);
      return Math.max(...ys) - Math.min(...ys);
    };
    expect(height("own")).toBeCloseTo(2 * 0.38 * 440);
    expect(height(null)).toBeLessThan(0.6 * height("own"));
  });

  // Its names are set outside its circle, so that has to hold its dots.
  it("keeps the topic's circle round its dots, however large they are drawn", () => {
    const points = Array.from({ length: 80 }, (_, i) => ({
      id: String(i),
      x: Math.cos(i) * Math.sqrt(i / 80),
      y: Math.sin(i) * Math.sqrt(i / 80),
      z: 0,
    }));
    const groups = [{ spatial: true, topic: { id: "own" }, points }];
    const project = makeProjection(
      { yaw: 0, tilt: 0, zoom: 1, left: 0, top: 0 },
      1198,
      440,
      true,
    );
    const [own] = layoutClusters(groups, 1198, 440, "own");
    const drawn = projectGroup(own, project);
    const held = (shown) =>
      shown.points.filter(
        (p) => Math.hypot(p.x - shown.x, p.y - shown.y) <= shown.radius,
      ).length / points.length;
    expect(held(displayGroup(drawn, false))).toBeLessThan(0.5);
    expect(held(displayGroup(drawn, false, 1, Infinity))).toBeGreaterThan(0.75);
  });
});

describe("a label's width", () => {
  // Guessed from its letters, a line to a label ended 30 pixels off its text.
  it("is that of its text, with the space between its parts", () => {
    const measure = (text, variant) => text.length * (variant === "s1" ? 5 : 4);
    expect(labelWidth("Refunds", ["120", "New"], measure)).toBe(
      35 + 6 + 12 + 6 + 12,
    );
    // Without a canvas it is still about right.
    expect(labelWidth("Refunds", "120")).toBeGreaterThan(50);
  });
});

describe("where the labels go", () => {
  const candidate = (extra) => ({
    key: "a",
    owner: "a",
    x: 300,
    y: 200,
    r: 30,
    w: 80,
    h: 16,
    priority: 50,
    ...extra,
  });
  const place = (candidates, obstacles = [], dots = [], memo = new Map()) =>
    placeLabels(candidates, obstacles, 600, 400, memo, dots);

  it("draws a line from a subtopic's name to the middle of its dots", () => {
    const own = Array.from({ length: 12 }, (_, i) => ({
      id: String(i),
      x: 250 + (i % 4) * 4 + (i > 5 ? 90 : 0),
      y: 200 + (i % 3) * 4,
      subtopic:
        i > 5
          ? { id: "w", name: "Write new code", sessions: 60 }
          : { id: "e", name: "Explain code", sessions: 40 },
    }));
    const group = {
      topic: { id: "topic", name: "Code", kind: "topic", size: 100 },
      x: 300,
      y: 200,
      radius: 70,
      points: own,
    };
    const candidates = labelCandidates({
      projected: [group],
      mode: "topic",
      focusTopic: "topic",
      width: 600,
      height: 400,
      exact: true,
    });
    const labels = place(candidates, [{ id: "topic", x: 300, y: 200, r: 70 }]);
    expect(labels.map((l) => l.name).sort()).toEqual([
      "Explain code",
      "Write new code",
    ]);
    for (const label of labels) {
      expect(from(label, label.x, label.y)).toBeLessThan(1);
      expect(onEdge(label)).toBe(true);
    }
    expect(leadersCross(labels[0].lead, labels[1].lead)).toBe(false);
  });

  it("leaves out a subtopic whose dots are out of the frame", () => {
    const dots = (id, x) =>
      Array.from({ length: 6 }, (_, i) => ({
        id: `${id}${i}`,
        x: x + (i % 3) * 4,
        y: 200 + (i % 2) * 4,
        subtopic: { id, name: `Sub ${id}`, sessions: 50 },
      }));
    const group = {
      topic: { id: "topic", name: "Code", kind: "topic", size: 100 },
      x: 300,
      y: 200,
      radius: 70,
      points: [...dots("in", 300), ...dots("out", -400)],
    };
    const candidates = labelCandidates({
      projected: [group],
      mode: "topic",
      zoom: 4,
      focusTopic: "topic",
      width: 600,
      height: 400,
      exact: true,
    });
    const labels = place(candidates, [{ id: "topic", x: 300, y: 200, r: 70 }]);
    expect(labels.map((l) => l.name)).toEqual(["Sub in"]);
  });

  it("says which name is the failing part's, with a line to one of its dots", () => {
    // Spread through the whole topic: no ring of its own.
    const points = Array.from({ length: 24 }, (_, i) => ({
      id: String(i),
      x: 300 + 60 * Math.cos(i),
      y: 200 + 60 * Math.sin(i),
      lobeId: i % 3 ? null : "bad",
    }));
    const group = {
      topic: {
        id: "topic",
        name: "Code",
        kind: "topic",
        size: 100,
        lobes: [{ id: "bad", name: "Broken code", size: 31, scattered: true }],
      },
      x: 300,
      y: 200,
      radius: 70,
      points,
    };
    const projected = [{ ...group, rings: lobeRings(group) }];
    const base = {
      projected,
      width: 600,
      height: 400,
      exact: true,
      showLobes: true,
    };
    const candidates = labelCandidates({
      ...base,
      mode: "topic",
      focusTopic: "topic",
    });
    const [label] = place(candidates, [{ id: "topic", x: 300, y: 200, r: 70 }]);
    expect(label).toMatchObject({
      name: "Broken code",
      said: "Failing: Broken code",
    });
    const ringed = points.filter((p) => p.lobeId);
    const nearest = Math.min(...ringed.map((p) => from(label, p.x, p.y)));
    expect(nearest).toBeLessThanOrEqual(4.01);
    expect(onEdge(label)).toBe(true);
    // On the whole map the legend says what the red dot is.
    const hub = labelCandidates({ ...base, selected: "topic" });
    expect(hub.find((c) => c.kind === "lobe").said).toBe("Broken code");
  });

  it("takes the side with the fewest of the group's own dots under it", () => {
    const strewn = (y, n) =>
      Array.from({ length: n }, (_, i) => ({
        x: 265 + i * 6,
        y,
        owner: "a",
      }));
    // Above is the first choice, where the group's own dots spread on.
    const [label] = place([candidate()], [], strewn(160, 9));
    expect(label.top).toBeGreaterThan(170);
    const [free] = place([candidate()]);
    expect(free.top).toBeLessThan(170);
  });

  it("lets no line run through the open group", () => {
    // The first way out for its name leads straight up through the open one.
    const open = { id: "open", x: 300, y: 120, r: 45, open: true };
    const walls = [
      { id: "b", x: 430, y: 200, r: 95 },
      { id: "c", x: 170, y: 200, r: 95 },
      { id: "d", x: 300, y: 320, r: 85 },
    ];
    const label = candidate({ keep: true, r: 10 });
    const [{ lead }] = place([label], [open, ...walls]);
    expect(lead).toHaveLength(4);
    for (let t = 0; t <= 1; t += 0.05) {
      const x = lead[0] + (lead[2] - lead[0]) * t;
      const y = lead[1] + (lead[3] - lead[1]) * t;
      expect(Math.hypot(x - open.x, y - open.y)).toBeGreaterThanOrEqual(45);
    }
  });

  it("leaves a faded name out rather than far off on a long line", () => {
    const crowd = [{ id: "z", x: 300, y: 200, r: 170 }];
    const kept = candidate({ keep: true });
    expect(place([kept], crowd)).toHaveLength(1);
    expect(place([{ ...kept, faded: true }], crowd)).toHaveLength(0);
  });

  it("never puts one name over another as its last resort", () => {
    // A frame with room for one name only.
    const two = ["a", "b"].map((key) =>
      candidate({ key, owner: key, x: 50, y: 20, r: 4, keep: true }),
    );
    const shown = placeLabels(two, [], 100, 30, new Map(), []);
    expect(shown).toHaveLength(1);
  });

  it("goes out the same way again when it goes out on a line", () => {
    const memo = new Map();
    const label = candidate({ remember: true });
    const ring = (gone) =>
      Array.from({ length: 120 }, (_, i) => ({
        x: 300 + 44 * Math.cos(i / 19),
        y: 200 + 44 * Math.sin(i / 19),
        owner: "z",
      })).filter((_, i) => !gone || i % 2);
    const [first] = place([label], [], ring(), memo);
    expect(first.lead).toHaveLength(4);
    // Something in its way for a moment sends it elsewhere.
    const block = candidate({
      key: "b",
      owner: "b",
      x: first.left + 40,
      y: first.top + 30,
      r: 4,
      priority: 90,
    });
    place([label, block], [], ring(), new Map(memo));
    const [again] = place([label], [], ring(true), memo);
    expect([again.left, again.top]).toEqual([first.left, first.top]);
  });

  // Placed afresh in every frame of a turn, names jumped from side to side.
  it("goes along with its group while the map turns, over no other name", () => {
    const turned = (key, x, y) => candidate({ key, owner: key, x, y });
    const before = place([turned("a", 150, 200), turned("b", 450, 200)]);
    const moved = carryLabels(
      [turned("a", 170, 210), turned("b", 440, 190), turned("new", 300, 300)],
      before,
    );
    expect(moved.map((l) => l.key)).toEqual(["a", "b"]);
    const shift = (key) => {
      const [was, is] = [before, moved].map((all) =>
        all.find((l) => l.key === key),
      );
      return [is.left - was.left, is.top - was.top];
    };
    expect(shift("a")).toEqual([20, 10]);
    expect(shift("b")).toEqual([-10, -10]);
    // Where the two would meet, one of them waits.
    const met = carryLabels(
      [turned("a", 300, 200), turned("b", 300, 200)],
      before.map((l) => ({ ...l, left: l.x, top: l.y })),
    );
    expect(met).toHaveLength(1);
  });
});
