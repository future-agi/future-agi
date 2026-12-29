// What the live conversation map draws over its dots, worked out from the
// server's clusters: the failing parts' rings, each group's count, which
// groups get a label and where a hover card goes.
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { TILT_3D } from "../conversationLayout";
import { LABEL_LIMIT, ZOOM_ALL, ZOOM_PARTS, labelWidth } from "./mapLabels";

const DAY = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
export const formatDay = (day) => (day ? DAY.format(new Date(day)) : "");
export const percent = (x) => `${Math.round(x * 100)}%`;

// The live map's week: the bracket's width, and Play's step.
export const WEEK = 7;
// A move's ring holds its dots' nearest share, at most this many times the
// halo they sit in.
const MOVE_CORE = 0.8;
const MOVE_HALO = 1.5;

const DAY_MS = 86400000;
/**
 * The first and last date a run of the map's days touches ("Nov 25", "Dec
 * 1"). Its days are 24 hours from `startsAt`, so a week that ends today at
 * noon starts a week ago at noon and touches eight dates, today with them.
 * Without `startsAt` each day is its own date.
 */
export function windowDates(days, start, length, startsAt = null) {
  const last = Math.min(days.length - 1, start + length - 1);
  const first = Date.parse(startsAt);
  if (!Number.isFinite(first))
    return [formatDay(days[start]), formatDay(days[last])];
  return [
    formatDay(first + start * DAY_MS),
    formatDay(first + (last + 1) * DAY_MS - 1),
  ];
}

/** The days a window covers, as people read them: "Nov 25 – Dec 1". */
export const windowLabel = (days, start, length, startsAt = null) =>
  windowDates(days, start, length, startsAt).join(" – ");

/**
 * When a run of the map's days begins and ends (`{start, end}`): each is 24
 * hours, and the last of them ends at `end`. Null without an end.
 */
export function windowRange(dayCount, start, length, end) {
  const last = Date.parse(end);
  if (!Number.isFinite(last)) return null;
  const at = (day) => new Date(last - (dayCount - day) * DAY_MS).toISOString();
  return { start: at(start), end: at(Math.min(dayCount, start + length)) };
}

/** Where Play goes next: the week one day on, or null at the end. */
export function nextWindow(start, dayCount) {
  return start >= Math.max(0, dayCount - WEEK) ? null : start + 1;
}

/**
 * With Compare on, a group that grew says so, and Other how much it shrank
 * as suggestions were split out of it. The server says which grew
 * (`flags.grew`), by the rule of the Topics list's Grew chip: against the
 * others, and its own count up. The badge writes that own change.
 */
export function compareBadge(topic) {
  const { size, prevSize, flags } = topic;
  if (flags?.new || !Number.isFinite(size) || !(prevSize > 0)) return null;
  const change = (size - prevSize) / prevSize;
  if (topic.kind !== "other" && flags?.grew && change > 0)
    return { text: `Grew +${Math.round(change * 100)}%`, up: true };
  if (topic.kind === "other" && change <= -0.1)
    return { text: `−${Math.round(-change * 100)}%`, up: false };
  return null;
}

export function failedShare(mix, size) {
  if (!mix || !size) return null;
  return ((mix.unresolved ?? 0) + (mix.escalated ?? 0)) / size;
}

/** Of a group of What the AI did, the share that failed with no error logged:
 * what paints it red, however few ended unresolved. Null where the map does
 * not say, or none did. */
export const quietShare = ({ quiet, size }) =>
  quiet > 0 && size > 0 ? Math.min(1, quiet / size) : null;

/** How much of a group failed, in words: "30% failed", or what failed quietly
 * beside what ended unresolved. */
export function failedWords(topic, labels = {}) {
  const { outcomeMix: mix, size } = topic;
  const failed = failedShare(mix, size);
  const quiet = quietShare(topic);
  if (quiet == null) return failed == null ? "" : `${percent(failed)} failed`;
  const unresolved = (labels.unresolved ?? "Unresolved").toLowerCase();
  const rest = mix
    ? ` · ${percent((mix.unresolved ?? 0) / size)} ${unresolved}`
    : "";
  return `${percent(quiet)} failed quietly${rest}`;
}

/** "Each dot ≈ 90 sessions", or that a dot is about one. */
export const dotWords = (n, { one = "session", many = "sessions" } = {}) =>
  n > 1
    ? `Each dot ≈ ${formatCount(n)} ${many}`
    : `Each dot is about one ${one}`;

// A group's failing part that is nearly all of it.
export const wholeLobe = (topic) => topic.lobes?.find((lobe) => lobe.whole);

// A failing part's ring this share of its group's halo or wider would
// circle most of the group: its dots are ringed one by one instead. (The
// demo's Refund part is 0.66 of its group: one ring; a UK part 0.84: dots.)
export const SCATTERED_RING = 0.75;

// A small part (under a tenth of its group) whose ring would be half its
// group's halo or wider is ringed dot by dot too: a ring that size round
// so few reads as the group's own outline.
export const SMALL_PART = 0.1;
export const SMALL_PART_RING = 0.5;

// Where a group's failing parts sit on screen: each ring on the median of
// its dots, as a halo is, wide enough for four in five of them.
export function lobeRings(group) {
  const rings = [];
  for (const lobe of group.topic.lobes ?? []) {
    if (lobe.whole) continue;
    const dots = group.points.filter((p) => p.lobeId === lobe.id);
    if (dots.length < 3) continue;
    const xs = dots.map((p) => p.x).sort((a, b) => a - b);
    const ys = dots.map((p) => p.y).sort((a, b) => a - b);
    const x = xs[Math.floor(xs.length / 2)];
    const y = ys[Math.floor(ys.length / 2)];
    const gaps = dots.map((p) => Math.hypot(p.x - x, p.y - y));
    gaps.sort((a, b) => a - b);
    const r = Math.max(8, gaps[Math.floor((gaps.length - 1) * 0.8)] + 4);
    // A part whose dots are spread through the group: a ring round them
    // would read as the whole group's outline, so its own dots are ringed
    // instead, where they sit (and its label sits at their middle). Judged
    // on the map's own radii where the server sends them, so the camera
    // never flips it; else on the radii drawn.
    const world = Number(lobe.radius) / Number(group.topic.worldRadius);
    const share = Number(lobe.size) / Number(group.topic.size);
    const wide = Number.isFinite(share) && share > 0 && share < SMALL_PART;
    const reach = (ratio) =>
      Number.isFinite(world) && world > 0
        ? world >= ratio
        : group.radius > 0 && r >= ratio * group.radius;
    const scattered =
      Boolean(lobe.scattered) ||
      reach(SCATTERED_RING) ||
      (wide && reach(SMALL_PART_RING));
    if (scattered)
      rings.push({
        lobe,
        x,
        y,
        r: 8,
        dots: dots.length,
        scattered: true,
        members: dots.map((p) => ({ id: p.id, x: p.x, y: p.y })),
      });
    else rings.push({ lobe, x, y, r, dots: dots.length });
  }
  return rings;
}

// A flight to a group holds this share of its dots, and this much round them
// at zoom 1.
const FLIGHT_HOLDS = 0.75;
const FLIGHT_PAD = 8;

/**
 * Where Show me, a label, the list and Tab fly to: the middle of the group's
 * dots on screen (of its failing part's, for one), and the radius that holds
 * three in four of them, with the `share` of the view to give it. Not the
 * halo: it is drawn between 11 and 74 pixels at any zoom, so a flight that
 * framed it left a wide group's dots off the screen, and went closer with
 * every click. A part spread through its group is seen with the whole group.
 */
export function flightTarget(group, lobeId, zoom = 1) {
  const ring = group.rings?.find((r) => r.lobe.id === lobeId);
  const part = ring && group.points.filter((p) => p.lobeId === lobeId);
  const [dots, more] =
    ring && !ring.scattered ? [part] : [part || group.points, group.points];
  const middle = (axis) => {
    const at = dots.map((p) => p[axis]).sort((a, b) => a - b);
    return at[Math.floor(at.length / 2)];
  };
  const x = middle("x");
  const y = middle("y");
  const reach = (points) => {
    const gaps = points.map((p) => Math.hypot(p.x - x, p.y - y));
    gaps.sort((a, b) => a - b);
    return gaps[Math.ceil(FLIGHT_HOLDS * gaps.length) - 1];
  };
  return {
    x,
    y,
    radius: Math.max(reach(dots), reach(more ?? dots)) + FLIGHT_PAD * zoom,
    share: more ? 0.42 : 0.3,
  };
}

/**
 * The groups with the suggestions merged or ignored on this map no longer
 * drawn as islands (no dashed ring, halo or "Suggested" callout): their
 * dots draw as Other until the next read leaves them out, and a merge's
 * take its target's colour (SPEC-v9-map §6).
 */
export function withoutIslands(groups, decided, merged) {
  if (!decided?.size) return groups;
  const gone = groups.filter(
    (group) => decided.has(group.topic.id) && group.topic.kind === "emerging",
  );
  if (!gone.length) return groups;
  // Its dots join Other's group where the map draws one; else the island
  // itself reads as Other, under that name.
  const other = groups.find((group) => group.topic.kind === "other");
  const joined = other
    ? gone.flatMap((group) =>
        (group.points ?? []).map((p) => ({ ...p, source: other.topic })),
      )
    : [];
  // Other's label counts the sessions of an ignored island, as its dots
  // do; a merged island's go to its target after the sort run instead.
  const added = gone.reduce((sum, group) => {
    const size = group.topic.size;
    if (merged?.has(group.topic.id) || !Number.isFinite(size)) return sum;
    return sum + size;
  }, 0);
  return groups.flatMap((group) => {
    if (gone.includes(group)) {
      if (other) return [];
      const topic = { ...group.topic, kind: "other", emerging: null };
      return [{ ...group, topic: { ...topic, name: "Other", words: null } }];
    }
    if (group === other && joined.length) {
      const size = Number.isFinite(other.topic.size)
        ? other.topic.size + added
        : other.topic.size;
      return [
        {
          ...group,
          topic: { ...other.topic, size },
          points: [...(group.points ?? []), ...joined],
        },
      ];
    }
    return [group];
  });
}

/**
 * The suggestions added as topics on this map (`added`: island id → the
 * new topic's id), drawn at once as the design's just-added group: a solid
 * violet ring and a "Sorting" callout on the island's own dots, opening its
 * topic, not the suggestion, until the next read draws it so
 * (map.js:953,1231).
 */
export function withAdded(groups, added) {
  if (!added?.size) return groups;
  return groups.map((group) => {
    const { topic } = group;
    if (topic.kind !== "emerging" || !added.has(topic.id)) return group;
    const flags = { ...(topic.flags ?? {}), new: true, sorting: true };
    return {
      ...group,
      topic: {
        ...topic,
        kind: "added",
        topic_id: added.get(topic.id) ?? topic.topic_id ?? null,
        // A topic reads by its name, and by a new one once renamed.
        words: null,
        emerging: null,
        chips: [],
        flags,
      },
    };
  });
}

/**
 * Suggestions merged from the map, until the next sort run moves their
 * dots: each one's dots on screen, ringed (dotted), labelled "Moving into
 * <topic>" and drawn in that topic's colour.
 */
export function moveRings(projected, moves) {
  if (!moves?.length) return [];
  const where = new Map();
  const halo = new Map();
  for (const group of projected) {
    for (const p of group.points) {
      where.set(p.id, p);
      halo.set(p.id, group.radius);
    }
  }
  const rings = [];
  for (const move of moves) {
    const dots = [...move.ids].map((id) => where.get(id)).filter(Boolean);
    if (!dots.length) continue;
    const x = dots.reduce((s, p) => s + p.x, 0) / dots.length;
    const y = dots.reduce((s, p) => s + p.y, 0) / dots.length;
    // The ring holds the dots' core (the nearest 80%), never much past the
    // halo they sit in, so a few loose dots don't stretch it over the map.
    const far = dots
      .map((p) => Math.hypot(p.x - x, p.y - y))
      .sort((a, b) => a - b);
    const core = far[Math.floor(MOVE_CORE * (far.length - 1))];
    const own = halo.get(dots[0].id);
    const cap = Number.isFinite(own) && own > 0 ? own * MOVE_HALO : Infinity;
    const r = Math.min(core, cap) + 6;
    rings.push({ key: `move:${move.into.id}`, into: move.into, x, y, r });
  }
  return rings;
}

// A click on the map waits this long for a second one: a double-click
// flies in to the group and opens it, never the first click's dot (its
// drawer) or the pan that keeps the group beside its panel.
export const DOUBLE_CLICK_MS = 250;

// A slower double-click (still one to the system, which counts it in the
// click's `detail`) comes after the held click has opened its dot: for
// this long after, its second click closes that drawer and flies in.
export const LATE_DOUBLE_MS = 600;

/** Whether `event` is the second click of a double-click whose first one
 * opened a dot's drawer at `openedAt`. */
export const lateDouble = (event, openedAt, now = Date.now()) =>
  Number.isFinite(openedAt) &&
  (event?.detail ?? 0) >= 2 &&
  now - openedAt <= LATE_DOUBLE_MS;

/**
 * Holds a single click until no second one comes: `click(run)` runs `run`
 * after `delay` unless another click or `double()` comes first; `double()`
 * drops the held click. `cancel()` drops it too (on unmount).
 */
export function clickGate(delay = DOUBLE_CLICK_MS) {
  let timer = null;
  const cancel = () => {
    clearTimeout(timer);
    timer = null;
  };
  return {
    click(run) {
      cancel();
      timer = setTimeout(() => {
        timer = null;
        run();
      }, delay);
    },
    double: cancel,
    cancel,
  };
}

// A label dims when its group matches a filter less than half as much as
// the map as a whole does (map.js:929).
export const LOW_MATCH = 0.5;

/**
 * The groups whose labels dim under a filter: those matching it less than
 * half as much as the whole map does. A group's `match` is its matched
 * share of dots (0 for one with none in view); its faded dots are those a
 * filter leaves out. With no filter every share is 1 and none dims.
 */
export function lowMatchIds(groups) {
  let hit = 0;
  let all = 0;
  for (const group of groups) {
    const faded = [...(group.extra ?? []), ...(group.points ?? [])].filter(
      (p) => p.look === "faded",
    ).length;
    const shown = group.match === 0 ? 0 : (group.points ?? []).length;
    hit += shown;
    all += shown + faded;
  }
  const overall = all ? hit / all : 1;
  return new Set(
    groups
      .filter((group) => (group.match ?? 1) < LOW_MATCH * overall)
      .map((group) => group.topic.id),
  );
}

/** A group's count on its label: its exact size, else what is drawn. */
export function groupCount(group, exact) {
  if (exact && Number.isFinite(group.topic.size)) return group.topic.size;
  const sessions = group.points.reduce(
    (sum, p) => sum + (Number.isFinite(p.sessions) ? p.sessions : 1),
    0,
  );
  return Math.round(sessions);
}

/**
 * What a group is called on the map. A suggestion the model could not name
 * has its most distinctive words for a name ("method · cybercrime"): it reads
 * as a new group, and its panel and card say the words.
 */
export const groupName = (topic) => (topic.words ? "New group" : topic.name);

// What a group's label says after its name, for its width.
function labelExtra(topic, count, whole) {
  const since = topic.since ? ` · ${topic.since}` : "";
  const extra = [formatCount(count)];
  if (topic.kind === "emerging") extra[0] = `Suggested · ${extra[0]}${since}`;
  else if (topic.kind === "added") extra[0] = "Sorting";
  else if (topic.flags?.new) extra.push(`New${since}`);
  if (whole) extra.push(`● 90% ${whole.name}`);
  return extra;
}

function priorityOf(id, kind, rank, { selected, hovered, answerId }) {
  if (id === selected) return 100;
  if (id === hovered) return 95;
  if (kind === "emerging" || kind === "added") return 84;
  if (id === answerId) return 82;
  return 60 - rank;
}

const inFrame = (x, y, frame) =>
  x >= 0 && x <= frame.width && y >= 0 && y <= frame.height;

// The subtopics of a topic page's topic: one label each at the middle of
// its dots, placed outside the topic's halo with a line to that middle.
function subtopicLabels(group, frame, measure) {
  const parts = new Map();
  for (const p of group.points) {
    if (!p.subtopic?.id || p.lobeId) continue;
    const part = parts.get(p.subtopic.id) ?? { sub: p.subtopic, dots: [] };
    part.dots.push(p);
    parts.set(p.subtopic.id, part);
  }
  const labels = [];
  for (const { sub, dots } of parts.values()) {
    if (dots.length < 3) continue;
    const x = dots.reduce((s, p) => s + p.x, 0) / dots.length;
    const y = dots.reduce((s, p) => s + p.y, 0) / dots.length;
    const drawn = Math.round(dots.reduce((s, p) => s + (p.sessions ?? 1), 0));
    const count = Number.isFinite(sub.sessions) ? sub.sessions : drawn;
    labels.push({
      key: `sub:${sub.id}`,
      owner: `sub:${sub.id}`,
      kind: "sub",
      group,
      name: sub.name,
      count,
      x,
      y,
      r: group.radius,
      ring: true,
      line: true,
      // The circle may fill the map, with no room left beside it. One moved
      // out of the frame is not named inside it.
      keep: inFrame(x, y, frame),
      w: labelWidth(sub.name, formatCount(count), measure),
      h: 16,
      priority: 70,
    });
  }
  return labels;
}

// A feeling's lobes: its three biggest requests (the server's `parts`),
// each named at the middle of its dots once the map is zoomed in.
function partLabels(group, frame, measure) {
  const labels = [];
  for (const part of group.topic.parts ?? []) {
    const dots = group.points.filter((p) => p.links?.want === part.topic_id);
    if (dots.length < 3) continue;
    const x = dots.reduce((s, p) => s + p.x, 0) / dots.length;
    const y = dots.reduce((s, p) => s + p.y, 0) / dots.length;
    const size = group.topic.size ?? 0;
    const count = Math.round((part.share ?? 0) * size);
    // Its feeling owns it: that group's halo and failing-part rings never
    // block it (a request that is also a failing part, Confused's Cancel
    // subscription, lost its label to that part's ring), and all three in
    // the frame are named, out on a leader when crowded.
    labels.push({
      key: `part:${part.id}`,
      owner: group.topic.id,
      kind: "sub",
      group,
      name: part.name,
      count,
      x,
      y,
      r: 6,
      w: labelWidth(part.name, formatCount(count), measure),
      h: 16,
      keep: inFrame(x, y, frame),
      priority: 55,
    });
  }
  return labels;
}

/**
 * Who gets a label and what it says: the biggest groups (18 on the full
 * map), every suggested or sorting group, new topics, the "Show me" groups,
 * the selected and hovered ones; past 2.5× zoom every group in view, past
 * 4× the failing parts (and always those of the open group). `measure` is
 * how wide a text is drawn (mapLabels' textMeasure).
 */
export function labelCandidates({
  projected,
  mode = "full",
  zoom = 1,
  selected,
  hovered,
  highlights = new Set(),
  answerId,
  exact,
  showLobes,
  focusLobe,
  width,
  height,
  focusTopic,
  compare = false,
  measure = null,
}) {
  // Every group is ranked by size, Other too (mapdata.js:833): Other is
  // named by rank like any group, on the card when it is among the six.
  const ranked = [...projected];
  ranked.sort((a, b) => (b.topic.size ?? 0) - (a.topic.size ?? 0));
  const rank = new Map(ranked.map((g, i) => [g.topic.id, i]));
  // The Explore card names six groups in all, and its answer group counts
  // inside them (map.js:979: `rank < LABEL_N[mode] - ansOut`).
  const answerOut =
    mode === "card" &&
    Boolean(answerId) &&
    projected.some((g) => g.topic.id === answerId) &&
    (rank.get(answerId) ?? Infinity) >= LABEL_LIMIT.card;
  const limit = LABEL_LIMIT[mode] - (answerOut ? 1 : 0);
  const frame = { width, height };
  const out = [];
  for (const group of projected) {
    const { topic } = group;
    const { id, kind } = topic;
    const order = rank.get(id) ?? 40;
    const inView =
      group.x > -20 &&
      group.x < width + 20 &&
      group.y > -20 &&
      group.y < height + 20;
    const callout = kind === "emerging" || kind === "added";
    // The Explore card keeps to its six biggest (and its callouts): the
    // "Show me" groups and new topics are named on the full map only.
    const card = mode === "card";
    const always =
      order < limit ||
      callout ||
      (!card && Boolean(topic.flags?.new)) ||
      (!card && highlights.has(id)) ||
      id === answerId ||
      id === selected ||
      id === hovered ||
      (!card && kind === "other");
    const whole = showLobes ? wholeLobe(topic) : null;
    const count = groupCount(group, exact);
    const name =
      kind === "behaviour" && topic.shortName
        ? topic.shortName
        : groupName(topic);
    const badge = compare && exact ? compareBadge(topic) : null;
    const extra = labelExtra(topic, count, whole);
    if (badge) extra.push(badge.text);
    const w = labelWidth(name, extra, measure) + (callout ? 12 : 0);
    // A topic page names its topic's subtopics around it, not the topic.
    if (id === focusTopic) out.push(...subtopicLabels(group, frame, measure));
    else if (always || (zoom > ZOOM_ALL && inView)) {
      out.push({
        key: id,
        owner: id,
        kind: callout ? kind : "group",
        group,
        name,
        count,
        whole,
        badge,
        selected: id === selected,
        x: group.x,
        y: group.y,
        r: group.radius,
        ring: callout || Boolean(whole) || id === selected,
        w,
        h: callout ? 18 : 16,
        remember: true,
        // The biggest groups under the cap are always named while in view:
        // crowded, the label moves out on a leader rather than going
        // missing.
        keep: order < LABEL_LIMIT[mode] && inView,
        priority: priorityOf(id, kind, order, { selected, hovered, answerId }),
      });
    }
    if (zoom > ZOOM_ALL && inView)
      out.push(...partLabels(group, frame, measure));
    const parts =
      showLobes &&
      (zoom > ZOOM_PARTS || id === selected || id === focusTopic || focusLobe);
    if (!parts) continue;
    for (const ring of group.rings ?? []) {
      if (focusLobe && ring.lobe.id !== focusLobe && id !== selected) continue;
      const size = Number.isFinite(ring.lobe.size) ? ring.lobe.size : ring.dots;
      // Among a topic page's subtopics it says what it is.
      const { name: part } = ring.lobe;
      const said = id === focusTopic ? `Failing: ${part}` : part;
      out.push({
        key: `lobe:${ring.lobe.id}`,
        owner: id,
        kind: "lobe",
        group,
        lobe: ring.lobe,
        name: ring.lobe.name,
        said,
        count: size,
        x: ring.x,
        y: ring.y,
        r: ring.r,
        ring: true,
        // Spread out it has no ring of its own: a line goes to one of its
        // ringed dots.
        line: Boolean(ring.scattered),
        dots: ring.members,
        w: labelWidth(said, formatCount(size), measure) + 14,
        h: 16,
        priority: 75,
      });
    }
  }
  return out;
}

// A card at least 14px from the pointer, below-right first, never over the
// hovered group's label (`avoid`) and inside the frame.
export function cardSpot(at, size, frame, avoid) {
  const [w, h] = size;
  const spots = [
    [at.x + 14, at.y + 14],
    [at.x - w - 14, at.y + 14],
    [at.x + 14, at.y - h - 14],
    [at.x - w - 14, at.y - h - 14],
  ];
  const fits = ([x, y]) =>
    x >= 4 && y >= 4 && x + w <= frame.width - 4 && y + h <= frame.height - 4;
  const covers = ([x, y]) =>
    Boolean(avoid) &&
    x < avoid[2] &&
    x + w > avoid[0] &&
    y < avoid[3] &&
    y + h > avoid[1];
  let spot = spots.find((s) => fits(s) && !covers(s));
  if (!spot) spot = spots.find(fits);
  if (!spot) {
    spot = [
      Math.max(4, Math.min(frame.width - w - 4, at.x + 14)),
      Math.max(4, Math.min(frame.height - h - 4, at.y + 14)),
    ];
  }
  return { left: spot[0], top: spot[1] };
}

// The floor grid under the 3D map: faint at the full tilt, fading out as
// the view flattens, gone from above (2D).
export function floorFade(tilt, mode = "light") {
  const tilted = Math.min(1, Math.max(0, tilt / TILT_3D));
  return tilted * (mode === "dark" ? 0.3 : 0.55);
}

/**
 * One frame of the move to another grouping: each dot that was on the map
 * before part way (`progress`, 0 to 1) from where it was (`origins`, by id)
 * to its new place; a dot new to the map is marked entering, to fade in.
 */
export function morphPoints(projected, origins, progress) {
  return projected.map((g) => ({
    ...g,
    points: g.points.map((p) => {
      const from = origins.get(p.id);
      if (!from) return { ...p, entering: true };
      return {
        ...p,
        x: from.x + progress * (p.x - from.x),
        y: from.y + progress * (p.y - from.y),
      };
    }),
  }));
}

// The Explore map tile's box.
// DOTS_W: the width a dashboard's small map draws its dots in.
export const TILE = { W: 120, H: 48, PAD: 7, DOTS_W: 320 };

/**
 * A dashboard's small map: the read's dots fitted into TILE.DOTS_W ×
 * `height` with the map's proportions kept, those in the failing part of
 * the biggest group that has one marked `failing` (the tile's red disc).
 */
export function tileDots(clusters, points, height) {
  const { DOTS_W, PAD } = TILE;
  const shown = (points ?? []).filter(
    (p) => Number.isFinite(p.x) && Number.isFinite(p.y),
  );
  if (shown.length < 2) return [];
  const withParts = (clusters ?? []).filter(
    (c) =>
      c.kind !== "other" &&
      c.size > 0 &&
      c.lobes?.length > 0 &&
      !c.flags?.merged,
  );
  const failing = [...withParts].sort((a, b) => b.size - a.size)[0];
  const parts = new Set((failing?.lobes ?? []).map((l) => l.id));
  const xs = shown.map((p) => p.x);
  const ys = shown.map((p) => p.y);
  const [x0, x1] = [Math.min(...xs), Math.max(...xs)];
  const [y0, y1] = [Math.min(...ys), Math.max(...ys)];
  const scale = Math.min(
    (DOTS_W - 2 * PAD) / (x1 - x0 || 1),
    (height - 2 * PAD) / (y1 - y0 || 1),
  );
  const left = (DOTS_W - (x1 - x0) * scale) / 2;
  const top = (height - (y1 - y0) * scale) / 2;
  return shown.map((p) => ({
    id: p.id,
    x: left + (p.x - x0) * scale,
    y: top + (y1 - p.y) * scale,
    failing: Boolean(p.lobe_id) && parts.has(p.lobe_id),
  }));
}

/** Discs for the Explore map tile, from the map read's clusters (Other
 * left out): each group where the map puts it, sized by its sessions. */
export function tileDiscs(clusters) {
  const { W, H, PAD } = TILE;
  const shown = (clusters ?? []).filter(
    (c) =>
      c.kind !== "other" &&
      c.size > 0 &&
      Array.isArray(c.centroid) &&
      !c.flags?.merged,
  );
  if (!shown.length) return [];
  const failing = shown
    .filter((c) => c.lobes?.length)
    .sort((a, b) => b.size - a.size)[0];
  const xs = shown.map((c) => c.centroid[0]);
  const ys = shown.map((c) => c.centroid[1]);
  const [x0, x1] = [Math.min(...xs), Math.max(...xs)];
  const [y0, y1] = [Math.min(...ys), Math.max(...ys)];
  const peak = Math.max(...shown.map((c) => c.size));
  return shown.map((c) => ({
    id: c.id,
    x: PAD + ((c.centroid[0] - x0) / (x1 - x0 || 1)) * (W - 2 * PAD),
    y: PAD + (1 - (c.centroid[1] - y0) / (y1 - y0 || 1)) * (H - 2 * PAD),
    r: 2 + 5 * Math.sqrt(c.size / peak),
    failing: c === failing,
    suggested: c.kind === "emerging",
  }));
}

const disc = (p) => `M${p.x.toFixed(1)},${p.y.toFixed(1)}h0.01`;
const ring = (p, r) => {
  const x = (p.x - r).toFixed(1);
  const y = p.y.toFixed(1);
  return `M${x},${y}a${r},${r} 0 1,0 ${2 * r},0a${r},${r} 0 1,0 ${-2 * r},0`;
};

/**
 * The dots as a few SVG paths: one per colour and opacity, filled dots as
 * round caps and hollow ones (placed since the nightly refresh) as rings,
 * instead of a node per session.
 */
export function dotLayers(points, colorOf, size, opacityOf) {
  const layers = new Map();
  for (const p of points) {
    const opacity = opacityOf ? Math.round(opacityOf(p) * 100) / 100 : 0.85;
    const key = [colorOf(p), p.placed ? 1 : 0, opacity].join("|");
    if (!layers.has(key)) {
      layers.set(key, {
        key,
        color: colorOf(p),
        hollow: Boolean(p.placed),
        opacity,
        parts: [],
      });
    }
    layers.get(key).parts.push(p.placed ? ring(p, size / 2) : disc(p));
  }
  return [...layers.values()].map(({ parts, ...layer }) => ({
    ...layer,
    d: parts.join(""),
  }));
}
