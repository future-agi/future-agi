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
const NAME_PX = 6.8;
const COUNT_PX = 6.2;
const HEIGHT = 18;
// How far out a label moves from its halo: near first, then further for
// a label that must show, then over the crowd on a leader.
const NEAR_GAPS = [10, 26, 46, 70];
const FAR_GAPS = [100, 140, 190];
const LOOSE_GAPS = [26, 46, 70, 100, 140, 190];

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

function segmentHits(line, rect) {
  for (let t = 0; t <= 1; t += 0.1) {
    const x = line[0] + (line[2] - line[0]) * t;
    const y = line[1] + (line[3] - line[1]) * t;
    if (x > rect[0] && x < rect[2] && y > rect[1] && y < rect[3]) return true;
  }
  return false;
}

/** A label's width from its text, at the map's label sizes. */
export function labelWidth(name, extra = "") {
  return Math.round(
    String(name).length * NAME_PX + String(extra).length * COUNT_PX + 10,
  );
}

/**
 * Places `candidates` ({ key, x, y, r, w, h, priority, ring, own }) inside
 * a `width` × `height` frame around `obstacles` (halos and rings: { id, x,
 * y, r, ring }). Returns the placed ones with their box and, when it sits
 * apart, its leader line. `memo` keeps each key's chosen spot.
 */
export function placeLabels(candidates, obstacles, width, height, memo) {
  const placed = [];
  const leads = [];
  const out = [];
  const sorted = [...candidates].sort((a, b) => b.priority - a.priority);
  // A label's own halo and failing parts never block it.
  const mine = (o, c) =>
    o.id === c.key || o.id === c.owner || (o.owner && o.owner === c.owner);
  const foreign = (rect, c) => {
    const own = near(rect, c.x, c.y) - Math.max(4, c.r);
    return obstacles.some(
      (o) => !mine(o, c) && near(rect, o.x, o.y) - o.r < own + 4,
    );
  };
  // `loose`: only the frame, other labels and their leaders block, for a
  // label that must show (`keep`) when every clean spot is taken.
  const blocked = (rect, c, lead, loose = false) => {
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
    return obstacles.some((o) => {
      if (mine(o, c)) return false;
      const gap = near(rect, o.x, o.y);
      if (o.ring && gap < o.r + 2 && far(rect, o.x, o.y) > o.r - 2) return true;
      return gap < o.r * (lead ? 1 : 0.78);
    });
  };
  // Out to the side, on a thin leader that crosses no other label. A
  // `loose` spot may sit over other groups' dots, so it always gets one.
  const aside = (c, w, h, R, gaps = NEAR_GAPS, loose = false) => {
    for (const gap of gaps) {
      for (const angle of [-90, 0, 180, 90, -45, -135, 45, 135]) {
        const ux = Math.cos((angle * Math.PI) / 180);
        const uy = Math.sin((angle * Math.PI) / 180);
        const px = c.x + ux * (R + gap);
        const py = c.y + uy * (R + gap);
        const x = ux > 0.3 ? px : ux < -0.3 ? px - w : px - w / 2;
        const y = uy < -0.3 ? py - h : uy > 0.3 ? py : py - h / 2;
        const spot = [x, y, x + w, y + h];
        if (blocked(spot, c, true, loose)) continue;
        const tx = Math.max(spot[0], Math.min(spot[2], c.x));
        const ty = Math.max(spot[1], Math.min(spot[3], c.y));
        const d = Math.hypot(tx - c.x, ty - c.y) || 1;
        const line = [
          c.x + ((tx - c.x) / d) * R,
          c.y + ((ty - c.y) / d) * R,
          tx,
          ty,
        ];
        if (placed.some((p) => segmentHits(line, p))) continue;
        return { rect: spot, lead: loose || gap > 10 ? line : null };
      }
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
    if (kept != null && spots[kept] && !blocked(spots[kept], c)) {
      rect = spots[kept];
    } else {
      const index = spots.findIndex((spot) => !blocked(spot, c));
      if (index >= 0) {
        rect = spots[index];
        if (memo && c.remember) memo.set(c.key, index);
      }
    }
    if (!rect) {
      // A label the map always shows (one of the biggest groups) moves
      // further out, then, with no clean spot left, over the crowd on a
      // leader, rather than going missing: the labelled set never depends
      // on the projection.
      let found = aside(c, w, h, R);
      if (!found && c.keep) found = aside(c, w, h, R, FAR_GAPS);
      if (!found && c.keep) found = aside(c, w, h, R, LOOSE_GAPS, true);
      if (found) {
        rect = found.rect;
        lead = found.lead;
      }
    }
    if (!rect && (c.priority >= 95 || c.keep)) {
      const [x, y] = spots[0];
      const left = Math.max(EDGE, Math.min(width - w - EDGE, x));
      const top = Math.max(EDGE, Math.min(height - h - EDGE, y));
      rect = [left, top, left + w, top + h];
    }
    if (!rect) continue;
    placed.push([rect[0] - PAD, rect[1] - PAD, rect[2] + PAD, rect[3] + PAD]);
    if (lead) leads.push(lead);
    out.push({ ...c, left: rect[0], top: rect[1], lead });
  }
  return out;
}
