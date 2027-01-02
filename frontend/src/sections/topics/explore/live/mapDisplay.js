// Only screen-space collisions are displaced. Keep one point per exact
// sample and retain the original projection for toggling and attribution.
// A fixed pixel footprint bounds work per bucket even in dense maps.
const ANGLE = Math.PI * (3 - Math.sqrt(5));
const bin = (p) => Math.round(p.x / 5) + ":" + Math.round(p.y / 5);

// A halo is at most this wide, so that a loose group does not cover the map;
// zoomed in it grows with its dots, or most of them would lie outside it.
const HALO_MIN = 11;
const HALO_MAX = 74;

/** `widest`: how wide its halo may be, unzoomed. A topic page's topic, which
 * its map is laid out for, has no such limit. */
export function displayGroup(group, spread, zoom = 1, widest = HALO_MAX) {
  if (!group.spatial || !group.points.length) return group;
  const buckets = new Map();
  for (const point of group.points) {
    const id = bin(point);
    if (!buckets.has(id)) buckets.set(id, []);
    buckets.get(id).push(point);
  }
  const points = [];
  for (const bucket of buckets.values()) {
    const total = bucket.length;
    const radius = Math.min(42, 4.9 * Math.sqrt(total));
    for (let i = 0; i < total; i++) {
      const p = bucket[i];
      if (!spread || total === 1) {
        points.push(p);
        continue;
      }
      const theta = i * ANGLE;
      const distance = radius * Math.sqrt((i + 0.5) / total);
      points.push({
        ...p,
        x: p.x + Math.cos(theta) * distance,
        y: p.y + Math.sin(theta) * distance,
      });
    }
  }
  // The label points at the median of the visible members. A few
  // outliers should never move the label into a neighbouring cluster.
  const median = (values) => {
    values.sort((a, b) => a - b);
    return (
      (values[Math.floor((values.length - 1) / 2)] +
        values[Math.floor(values.length / 2)]) /
      2
    );
  };
  const x = median(points.map((p) => p.x));
  const y = median(points.map((p) => p.y));
  const distances = points
    .map((p) => Math.hypot(x - p.x, y - p.y))
    .sort((a, b) => a - b);
  const size = distances[Math.floor((distances.length - 1) * 0.75)];
  // A suggestion's island keeps the ring the layout gave it, on one scale
  // for every island (its share of the map), so a bigger island always
  // draws the bigger ring; its dots' spread would size each on its own.
  const island =
    group.topic?.kind === "emerging" &&
    group.topic?.worldRadius > 0 &&
    Number.isFinite(group.radius);
  const most = widest * Math.max(1, zoom);
  return {
    ...group,
    points,
    x,
    y,
    radius: Math.max(
      HALO_MIN,
      Math.min(most, island ? group.radius : size + 8),
    ),
    overlapping: buckets.size < points.length,
  };
}

// A new topic's halo is at most this much wider than its size gives on
// the scale of the groups around it.
const NEW_HALO_SLACK = 1.25;

// A topic made after the nightly layout ran (the read's
// flags.since_layout): its units keep the places the layout gave them.
const sinceLayout = (g) =>
  g.topic?.kind === "topic" && Boolean(g.topic?.flags?.since_layout);

/**
 * A topic sorted in since the nightly layout keeps its units where they
 * were drawn, spread among their neighbours: its halo is sized from its
 * size on the scale of the other groups (radius ∝ √size, their median
 * radius per √size), not from its dots' spread, so it never swallows a
 * neighbour until the nightly layout draws it together. A topic the
 * layout drew (new this week or not) keeps the halo its dots give it.
 */
export function capNewHalos(groups) {
  const scales = groups
    .filter(
      (g) =>
        g.topic?.kind === "topic" &&
        !sinceLayout(g) &&
        g.topic?.size > 0 &&
        g.radius > 0,
    )
    .map((g) => g.radius / Math.sqrt(g.topic.size))
    .sort((a, b) => a - b);
  if (!scales.length) return groups;
  const scale = scales[Math.floor(scales.length / 2)];
  return groups.map((g) => {
    if (!sinceLayout(g)) return g;
    if (!(g.topic.size > 0)) return g;
    const cap = Math.max(11, NEW_HALO_SLACK * scale * Math.sqrt(g.topic.size));
    return g.radius > cap ? { ...g, radius: cap } : g;
  });
}

// Keep callouts in side lanes on wide screens and prioritize the active
// group. Sorting by actual vertical order avoids crossed leader lines.
export function spatialLabels(groups, width, height, selected) {
  const desktop = width >= 700;
  const pad = desktop ? 24 : 6;
  const line = desktop ? 42 : 34;
  const maxPerSide = Math.min(10, Math.floor((height - 2 * pad) / line));
  const widthOf = desktop
    ? Math.min(224, width * 0.235)
    : Math.min(width * 0.37, 168);
  const lanes = [[], []];
  const ranked = groups
    .filter((g) => g.x >= 0 && g.y >= 0 && g.x <= width && g.y <= height)
    .sort(
      (a, b) =>
        Number(b.topic.id === selected) - Number(a.topic.id === selected) ||
        b.points.length - a.points.length,
    );
  for (const group of ranked) {
    const side = group.x < width / 2 ? 0 : 1;
    if (lanes[side].length < maxPerSide) lanes[side].push(group);
  }
  return lanes.flatMap((items, side) => {
    items.sort((a, b) => a.y - b.y);
    const spread = Math.max(
      line,
      Math.min(72, (height - 2 * pad) / Math.max(1, items.length)),
    );
    let floor = pad;
    return items.map((group, i) => {
      const top = Math.min(
        Math.max(floor, group.y - 14),
        height - pad - spread * (items.length - i),
      );
      floor = top + spread;
      const w = Math.min(widthOf, group.topic.name.length * 7 + 74);
      const elbow = side ? width - pad - widthOf : pad + widthOf;
      const left = side ? elbow : elbow - w;
      return { group, left, top, w, edge: elbow, side };
    });
  });
}
