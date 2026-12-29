// Where the conversation map's group labels go. Each label sits just outside
// its group's halo (above, right, below or left, then the diagonals), never
// on another label, another group's dots or a ring, and never nearer another
// group than its own; with no clean spot it moves out to the side on a thin
// leader line. Labels keep the side they first got, so they do not jump when
// a filter or panel changes what is drawn.

// How many groups are always labelled, by map size; zooming in past 2.5×
// labels every group in view and past 4× the failing parts.
export const LABEL_LIMIT = { full: 18, card: 6, topic: 4 };
export const ZOOM_ALL = 2.5;
export const ZOOM_PARTS = 4;
const PAD = 3;
const EDGE = 4;
const NAME_PX = 6.1;
const COUNT_PX = 5.6;
const HEIGHT = 16;
// Between the parts of a label: its name, its count and what else it says.
const GAP = 6;
// How far out a label moves from its halo: near first, then further for
// a label that must show, then over the crowd on a leader.
const NEAR_GAPS = [10, 26, 46, 70];
const FAR_GAPS = [100, 140, 190];
const LOOSE_GAPS = [26, 46, 70, 100, 140, 190];
const ANGLES = [-90, 0, 180, 90, -45, -135, 45, 135];
// A label with no clean spot beside its halo tries these first, before
// one over another group's dots (QA: Shipping costs over Other's).
const SHORT_GAPS = [10, 26];
// Other groups' dots under a spot: the grid's cell, and how many dots of
// other groups (Other's too) a clean spot may cover.
const CELL = 12;
const FOREIGN_DOTS = 2;
// A line to a dot stops at the ring round it.
const DOT_RING = 4;

/** Whether a suggestion's name is only its most distinctive words ("method ·
 * cybercrime"), given when the model could not name it: they come in small
 * letters. */
export const isWordList = (name) =>
  name.includes(" · ") && name === name.toLowerCase();

/** Dots ({x, y, owner}) by grid cell, to count the ones under a spot. */
function dotGrid(dots) {
  const grid = new Map();
  for (const dot of dots ?? []) {
    if (!Number.isFinite(dot?.x) || !Number.isFinite(dot?.y)) continue;
    const key = `${Math.floor(dot.x / CELL)}:${Math.floor(dot.y / CELL)}`;
    const cell = grid.get(key);
    if (cell) cell.push(dot);
    else grid.set(key, [dot]);
  }
  return grid;
}

/** How many dots inside `rect` are `owner`'s and how many are others'. */
function dotsUnder(grid, rect, owner) {
  const under = { own: 0, others: 0 };
  if (!grid.size) return under;
  const inside = (dot) =>
    dot.x > rect[0] && dot.x < rect[2] && dot.y > rect[1] && dot.y < rect[3];
  const [left, top] = [Math.floor(rect[0] / CELL), Math.floor(rect[1] / CELL)];
  const [right, bottom] = [
    Math.floor(rect[2] / CELL),
    Math.floor(rect[3] / CELL),
  ];
  for (let i = left; i <= right; i += 1) {
    for (let j = top; j <= bottom; j += 1) {
      for (const dot of grid.get(`${i}:${j}`) ?? []) {
        if (inside(dot)) under[dot.owner === owner ? "own" : "others"] += 1;
      }
    }
  }
  return under;
}

const near = (r, x, y) => {
  const dx = Math.max(r[0] - x, 0, x - r[2]);
  const dy = Math.max(r[1] - y, 0, y - r[3]);
  return Math.hypot(dx, dy);
};
const far = (r, x, y) =>
  Math.max(
    Math.hypot(r[0] - x, r[1] - y),
    Math.hypot(r[2] - x, r[1] - y),
    Math.hypot(r[0] - x, r[3] - y),
    Math.hypot(r[2] - x, r[3] - y),
  );
const overlaps = (a, b) =>
  a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1];
const padded = (r) => [r[0] - PAD, r[1] - PAD, r[2] + PAD, r[3] + PAD];

function segmentHits(line, rect) {
  for (let t = 0; t <= 1; t += 0.1) {
    const x = line[0] + (line[2] - line[0]) * t;
    const y = line[1] + (line[3] - line[1]) * t;
    if (x > rect[0] && x < rect[2] && y > rect[1] && y < rect[3]) return true;
  }
  return false;
}

/** Whether a line passes through a circle ({x, y, r}). */
function segmentCuts([x1, y1, x2, y2], { x, y, r }) {
  const [dx, dy] = [x2 - x1, y2 - y1];
  const long = dx * dx + dy * dy || 1;
  const t = Math.max(0, Math.min(1, ((x - x1) * dx + (y - y1) * dy) / long));
  return Math.hypot(x1 + t * dx - x, y1 + t * dy - y) < r;
}

// Whether two leader lines ([x1, y1, x2, y2]) cross.
export function leadersCross(a, b) {
  // Which side of line `l` the point (x, y) is on: -1, 0 or 1.
  const side = (l, x, y) =>
    Math.sign((l[2] - l[0]) * (y - l[1]) - (l[3] - l[1]) * (x - l[0]));
  return (
    side(a, b[0], b[1]) * side(a, b[2], b[3]) < 0 &&
    side(b, a[0], a[1]) * side(b, a[2], a[3]) < 0
  );
}

/**
 * How wide a text of the map is drawn: `(text, variant) => px`, in the
 * theme's own font. Null where there is no canvas to measure on.
 */
export function textMeasure(typography) {
  const context =
    typeof CanvasRenderingContext2D !== "undefined"
      ? document.createElement("canvas").getContext("2d")
      : null;
  if (!context) return null;
  const root = parseFloat(getComputedStyle(document.documentElement).fontSize);
  const font = (variant, weight) =>
    `${weight} ${parseFloat(typography[variant].fontSize) * root}px ${typography.fontFamily}`;
  const fonts = { s1: font("s1", 500), s3: font("s3", 400) };
  return (text, variant) => {
    context.font = fonts[variant];
    return context.measureText(text).width;
  };
}

/** A label's width from its name and what it says after it (`extra`, a text
 * or a few), measured; from the number of letters without `measure`. A line
 * to a label ends at its edge, so a guess left it short of the text. */
export function labelWidth(name, extra = "", measure = null) {
  const rest = [extra].flat().filter(Boolean);
  if (measure)
    return Math.ceil(
      rest.reduce(
        (sum, text) => sum + GAP + measure(text, "s3"),
        measure(String(name), "s1"),
      ),
    );
  return Math.round(
    String(name).length * NAME_PX + rest.join(" ").length * COUNT_PX + 10,
  );
}

/**
 * Places `candidates` ({ key, x, y, r, w, h, priority, ring, own }) inside
 * a `width` × `height` frame around `obstacles` (halos and rings: { id, x,
 * y, r, ring, open }) and off other groups' `dots` ({ x, y, owner }, Other's
 * too). Returns the placed ones with their box and, when it sits apart, its
 * leader line. `memo` keeps each key's chosen side: a label keeps it while
 * it clashes with no other label, and a side it can't take for now (a
 * filter, a longer count) is not forgotten; it keeps the way a label went out
 * on a line too. A candidate that is `line` always gets its line, to its own
 * place or to the nearest of its `dots`; one that is `faded` goes missing
 * rather than far out. No line passes through the `open` group's halo.
 */
export function placeLabels(
  candidates,
  obstacles,
  width,
  height,
  memo,
  dots = null,
) {
  // The names placed, and the same with the room kept round each.
  const named = [];
  const placed = [];
  const leads = [];
  const out = [];
  const grid = dotGrid(dots);
  const sorted = [...candidates].sort((a, b) => b.priority - a.priority);
  // A label's own halo and failing parts never block it.
  const mine = (o, c) =>
    o.id === c.key || o.id === c.owner || (o.owner && o.owner === c.owner);
  // `halos`: only other groups' halos count, not their rings (which a
  // filter redraws).
  const foreign = (rect, c, halos = false) => {
    const own = near(rect, c.x, c.y) - Math.max(4, c.r);
    return obstacles.some(
      (o) =>
        !mine(o, c) &&
        !(halos && o.ring) &&
        near(rect, o.x, o.y) - o.r < own + 4,
    );
  };
  // The group a label names, whose own dots never block it; a move's ring
  // label belongs to no group.
  const groupOf = (c) => c.group?.topic?.id ?? c.owner ?? c.key;
  // `loose`: only the frame, other labels and their leaders block, for a
  // label that must show (`keep`) when every clean spot is taken. `dotted`:
  // other groups' dots block too (the first choice; a label with no spot
  // off them still takes one beside its group rather than going missing).
  const blocked = (rect, c, lead, loose = false, dotted = true) => {
    if (
      rect[0] < EDGE ||
      rect[1] < EDGE ||
      rect[2] > width - EDGE ||
      rect[3] > height - EDGE
    )
      return true;
    if (!lead && foreign(rect, c)) return true;
    if (placed.some((p) => overlaps(rect, p))) return true;
    if (leads.some((line) => segmentHits(line, rect))) return true;
    if (loose) return false;
    // Off another group's dots: a label there reads as theirs.
    if (
      dotted &&
      c.kind !== "move" &&
      dotsUnder(grid, rect, groupOf(c)).others > FOREIGN_DOTS
    )
      return true;
    return obstacles.some((o) => {
      if (mine(o, c)) return false;
      const gap = near(rect, o.x, o.y);
      if (o.ring && gap < o.r + 2 && far(rect, o.x, o.y) > o.r - 2) return true;
      return gap < o.r * (lead ? 1 : 0.78);
    });
  };
  // The line from what a label names to the label: from its halo, from its
  // very place (`line`) or from the nearest of its `dots`.
  const lineTo = (c, rect) => {
    let from = c;
    let R = c.line ? 0 : Math.max(4, c.r);
    if (c.dots?.length) {
      R = DOT_RING;
      from = c.dots.reduce((a, b) =>
        near(rect, b.x, b.y) < near(rect, a.x, a.y) ? b : a,
      );
    }
    const tx = Math.max(rect[0], Math.min(rect[2], from.x));
    const ty = Math.max(rect[1], Math.min(rect[3], from.y));
    const d = Math.hypot(tx - from.x, ty - from.y) || 1;
    return [
      from.x + ((tx - from.x) / d) * R,
      from.y + ((ty - from.y) / d) * R,
      tx,
      ty,
    ];
  };
  // A line runs through no label, no other line and not through the halo of
  // the open group, which it would seem to belong to.
  const clear = (line, c) =>
    !placed.some((p) => segmentHits(line, p)) &&
    !leads.some((other) => leadersCross(other, line)) &&
    !obstacles.some((o) => o.open && !mine(o, c) && segmentCuts(line, o));
  // The clean spot beside the halo with the fewest of the group's own dots
  // under it, the first one of those.
  const beside = (spots, c, dotted) => {
    let best = -1;
    let least = Infinity;
    spots.forEach((spot, i) => {
      if (blocked(spot, c, false, false, dotted)) return;
      if (c.line && !clear(lineTo(c, spot), c)) return;
      const { own } = dotsUnder(grid, spot, groupOf(c));
      if (own >= least) return;
      best = i;
      least = own;
    });
    return best;
  };
  // Out to the side, on a thin leader that crosses no other label. A
  // `loose` spot may sit over other groups' dots, so it always gets one. The
  // way it went out before is tried first.
  const aside = (c, w, h, R, gaps = NEAR_GAPS, loose = false) => {
    const ways = gaps.flatMap((gap) => ANGLES.map((angle) => [gap, angle]));
    const before = memo?.get(`lead:${c.key}`);
    if (before && gaps.includes(before[0])) ways.unshift(before);
    for (const [gap, angle] of ways) {
      const ux = Math.cos((angle * Math.PI) / 180);
      const uy = Math.sin((angle * Math.PI) / 180);
      const px = c.x + ux * (R + gap);
      const py = c.y + uy * (R + gap);
      const x = ux > 0.3 ? px : ux < -0.3 ? px - w : px - w / 2;
      const y = uy < -0.3 ? py - h : uy > 0.3 ? py : py - h / 2;
      const spot = [x, y, x + w, y + h];
      if (blocked(spot, c, true, loose)) continue;
      const line = lineTo(c, spot);
      if (placed.some((p) => segmentHits(line, p))) continue;
      const lead = loose || c.line || gap > 10 ? line : null;
      // A leader never crosses another (QA: Loyalty's over Cancel's).
      if (lead && !clear(lead, c)) continue;
      if (lead && c.remember) memo?.set(`lead:${c.key}`, [gap, angle]);
      return { rect: spot, lead };
    }
    return null;
  };
  for (const c of sorted) {
    const { w, h = HEIGHT } = c;
    const R = Math.max(4, c.r);
    const edge = c.ring ? R + 2 : R * 0.92;
    const slant = edge * 0.72 + 2;
    const spots = [
      [c.x - w / 2, c.y - edge - h - PAD],
      [c.x + edge + 4, c.y - h / 2],
      [c.x - w / 2, c.y + edge + PAD],
      [c.x - edge - 4 - w, c.y - h / 2],
      [c.x + slant, c.y - slant - h],
      [c.x + slant, c.y + slant],
      [c.x - slant - w, c.y - slant - h],
      [c.x - slant - w, c.y + slant],
    ].map(([x, y]) => [x, y, x + w, y + h]);
    let rect = null;
    let lead = null;
    const kept = memo?.get(c.key);
    // A remembered side holds while it is in the frame and on no other
    // label, so a filter or a count that changes doesn't flip it.
    if (
      kept != null &&
      spots[kept] &&
      !foreign(spots[kept], c, true) &&
      !blocked(spots[kept], c, true, true)
    ) {
      rect = spots[kept];
    } else {
      // Off other groups' dots first, then a little further out on a short
      // leader, else beside its group over their dots as before.
      let index = beside(spots, c, true);
      const short = index < 0 ? aside(c, w, h, R, SHORT_GAPS) : null;
      if (short) {
        rect = short.rect;
        lead = short.lead;
      } else if (index < 0) index = beside(spots, c, false);
      if (!rect && index >= 0) {
        rect = spots[index];
        // A remembered side that can't be used for now stays remembered.
        if (memo && c.remember && kept == null) memo.set(c.key, index);
      }
    }
    const must = c.keep && !c.faded;
    if (!rect) {
      // A label the map always shows (one of the biggest groups) moves
      // further out, then, with no clean spot left, over the crowd on a
      // leader, rather than going missing: the labelled set never depends
      // on the projection.
      let found = aside(c, w, h, R);
      if (!found && must) found = aside(c, w, h, R, FAR_GAPS);
      if (!found && must) found = aside(c, w, h, R, LOOSE_GAPS, true);
      if (found) {
        rect = found.rect;
        lead = found.lead;
      }
    }
    if (!rect && (c.priority >= 95 || must)) {
      const inFrame = spots.map(([x, y]) => {
        const left = Math.max(EDGE, Math.min(width - w - EDGE, x));
        const top = Math.max(EDGE, Math.min(height - h - EDGE, y));
        return [left, top, left + w, top + h];
      });
      // Close to another name, but never on it: two names on one another are
      // read as neither.
      rect = inFrame.find((spot) => !named.some((n) => overlaps(spot, n)));
      if (!rect && c.priority >= 95) [rect] = inFrame;
    }
    if (!rect) continue;
    if (c.line && !lead) lead = lineTo(c, rect);
    named.push(rect);
    placed.push(padded(rect));
    if (lead) leads.push(lead);
    out.push({ ...c, left: rect[0], top: rect[1], lead });
  }
  return out;
}

/**
 * The labels while the map moves: each stays where it was beside its group
 * (`before`, the labels of when it stood still) and goes along with it.
 * Placed afresh in every frame they jumped from side to side. One that would
 * come to lie on another is left out until the map stands still, as is a
 * label that was not there before.
 */
export function carryLabels(candidates, before) {
  const was = new Map(before.map((label) => [label.key, label]));
  const placed = [];
  const out = [];
  for (const c of [...candidates].sort((a, b) => b.priority - a.priority)) {
    const from = was.get(c.key);
    if (!from) continue;
    const [dx, dy] = [c.x - from.x, c.y - from.y];
    const [left, top] = [from.left + dx, from.top + dy];
    const rect = [left, top, left + c.w, top + (c.h ?? HEIGHT)];
    if (placed.some((p) => overlaps(rect, p))) continue;
    placed.push(rect);
    const lead = from.lead?.map((v, i) => v + (i % 2 ? dy : dx)) ?? null;
    out.push({ ...c, left, top, lead });
  }
  return out;
}
