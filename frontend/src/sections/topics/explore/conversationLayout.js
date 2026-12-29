// A point is one analysed session. Positions encode the report's category and
// subcategory assignments only. The run API does not expose embedding vectors.
import { isWordList } from "./live/mapLabels";
import { OUTCOME_OF } from "./topicsFromUnits";

const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
const TAU = 2 * Math.PI;

const unitDay = (unit) => {
  const ms = Date.parse(unit.time ?? "");
  return Number.isFinite(ms) ? new Date(ms).toISOString().slice(0, 10) : null;
};

function pointOf(unit, subtopic, source) {
  const score = Number(unit.facets?.sentiment);
  return {
    id: String(unit.unit_id),
    day: unitDay(unit),
    source,
    attrs: unit.facets?.attributes ?? {},
    errors: unit.metrics?.errors,
    subtopic,
    outcome: OUTCOME_OF[unit.facets?.outcome] ?? "unclear",
    sentiment:
      score >= 1 && score <= 5
        ? score < 3
          ? "negative"
          : score > 3
            ? "positive"
            : "neutral"
        : "unclear",
    label:
      unit.summary ||
      unit.facets?.summary ||
      unit.lens_answer ||
      unit.label ||
      "",
  };
}

// Pack the report's subtopics into separate lobes in each unit sphere.
// Sorting by stable ids keeps the points still through paging and filtering.
export function placeMembers(members) {
  const lobes = new Map();
  members.forEach((point) => {
    const key = point.subtopic?.id ?? "";
    if (!lobes.has(key)) lobes.set(key, []);
    lobes.get(key).push(point);
  });
  const ids = [...lobes.keys()].sort();
  return ids.flatMap((id, lobe) => {
    const points = lobes.get(id).sort((a, b) => a.id.localeCompare(b.id));
    const theta = (TAU * lobe) / ids.length;
    const r = ids.length === 1 ? 0 : 0.54;
    const width = r ? Math.min(0.48, 1.65 / ids.length) : 0.95;
    return points.map((point, i) => {
      const angle = GOLDEN_ANGLE * i + theta;
      const radius =
        points.length > 1 ? width * Math.sqrt((i + 0.5) / points.length) : 0;
      return {
        ...point,
        x: r * Math.cos(theta) + radius * Math.cos(angle),
        y: r * Math.sin(theta) + radius * Math.sin(angle),
        z: width * Math.sin(angle * 1.7) * 0.62,
      };
    });
  });
}

export function buildClusters(topics, categories, units, unitIds = null) {
  const allowed = unitIds == null ? null : new Set(Array.from(unitIds, String));
  const taxonomy = new Map(categories.map((c) => [c.id, c]));
  const source = new Map(topics.map((topic) => [topic.id, topic]));
  const members = new Map(topics.map((t) => [t.id, []]));
  const seen = new Set();
  units.forEach((unit) => {
    if (!unit?.unit_id || seen.has(String(unit.unit_id))) return;
    if (allowed && !allowed.has(String(unit.unit_id))) return;
    const child = taxonomy.get(unit.sub_category_id);
    const id = unit.category_id || child?.parent_id;
    if (!members.has(id)) return;
    seen.add(String(unit.unit_id));
    members
      .get(id)
      .push(
        pointOf(unit, child?.parent_id === id ? child : null, source.get(id)),
      );
  });
  const groups = topics
    .filter((topic) => members.get(topic.id).length)
    .map((topic, index) => ({
      topic,
      index,
      points: placeMembers(members.get(topic.id)),
    }));
  const days = [
    ...new Set(
      groups.flatMap((group) => group.points.map((p) => p.day).filter(Boolean)),
    ),
  ].sort();
  return { groups, days, total: seen.size };
}

export function summarizePoints(points) {
  const counts = {
    resolved: 0,
    partial: 0,
    escalated: 0,
    unresolved: 0,
    unclear: 0,
  };
  const children = new Map();
  points.forEach((point) => {
    counts[point.outcome] += 1;
    if (point.subtopic) {
      const { id, name } = point.subtopic;
      const sub = children.get(id) ?? { id, name, count: 0 };
      sub.count += 1;
      children.set(id, sub);
    }
  });
  return {
    sessions: points.length,
    outcomes: counts,
    subtopics: [...children.values()].sort((a, b) => b.count - a.count),
  };
}

// The full map opens tilted 35°; 2D is the same positions seen from above.
export const TILT_3D = (35 * Math.PI) / 180;
export const HOME = { yaw: 0, tilt: TILT_3D, zoom: 1, left: 0, top: 0 };
export const FLAT = { ...HOME, tilt: 0 };
export const ZOOM_MIN = 0.6;
export const ZOOM_MAX = 10;

export function cameraMove(start, dx, dy, orbit) {
  if (orbit) {
    return {
      ...start,
      yaw: start.yaw + dx / 150,
      tilt: Math.max(-1.2, Math.min(1.2, start.tilt + dy / 150)),
    };
  }
  return { ...start, left: start.left + dx, top: start.top + dy };
}

export function zoomCamera(start, factor) {
  return {
    ...start,
    zoom: Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, start.zoom * factor)),
  };
}

// Zoom by `factor` keeping the screen point `at` (offset from the centre of
// the view, in pixels) where it is: the wheel zooms toward the cursor.
export function zoomAround(start, factor, at) {
  const next = zoomCamera(start, factor);
  const k = next.zoom / start.zoom;
  return {
    ...next,
    left: at.x - (at.x - start.left) * k,
    top: at.y - (at.y - start.top) * k,
  };
}

// A step of a camera flight: `t` from 0 to 1, eased; the turn takes the
// short way round.
export function blendCamera(from, to, t) {
  const k = t < 0.5 ? 2 * t * t : 1 - (-2 * t + 2) ** 2 / 2;
  let turn = to.yaw - from.yaw;
  while (turn > Math.PI) turn -= 2 * Math.PI;
  while (turn < -Math.PI) turn += 2 * Math.PI;
  const mix = (key) => from[key] + (to[key] - from[key]) * k;
  return {
    yaw: from.yaw + turn * k,
    tilt: mix("tilt"),
    zoom: mix("zoom"),
    left: mix("left"),
    top: mix("top"),
  };
}

// The camera that frames `target` (a projected group: screen x, y and
// radius) at about `share` of the view, keeping the turn and tilt.
export function focusCamera(camera, target, width, height, share = 0.42) {
  const fit = (Math.min(width, height) * share) / Math.max(12, target.radius);
  const zoom = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, camera.zoom * fit));
  const k = zoom / camera.zoom;
  const dx = target.x - width / 2;
  const dy = target.y - height / 2;
  return {
    ...camera,
    zoom,
    left: (camera.left - dx) * k,
    top: (camera.top - dy) * k,
  };
}

// Fit a staggered set of cells to the actual viewport. The report's largest
// groups take the central cells. Size is relative to the largest group.
// `focus`: the topic whose dots the frame is for (a topic page's), or none.
export function layoutClusters(groups, width, height, focus = null) {
  const count = groups.length;
  if (!count) return [];
  if (groups[0].spatial) return layoutCloud(groups, width, height, focus);
  const cols = Math.max(
    1,
    Math.min(count, Math.round(Math.sqrt((count * width) / (height * 1.35)))),
  );
  const rows = Math.ceil(count / cols);
  const stepX = (width - 32) / cols;
  const stepY = (height - 40) / rows;
  const maxRadius = Math.max(8, Math.min(110, stepX * 0.33, stepY * 0.36));
  const maxCount = Math.max(...groups.map((g) => g.points.length));
  const cells = Array.from({ length: count }, (_, i) => {
    const row = Math.floor(i / cols);
    const items = Math.min(cols, count - row * cols);
    const column = i % cols;
    const stagger = items > 1 && rows > 1 ? (row % 2 ? 0.08 : -0.08) : 0;
    const x = (column - (items - 1) / 2 + stagger) * stepX;
    const y =
      (row -
        (rows - 1) / 2 +
        (items > 1 ? 0.09 * Math.sin(i * GOLDEN_ANGLE) : 0)) *
        stepY -
      10;
    return { x, y, distance: Math.hypot(x / width, y / height) };
  }).sort((a, b) => a.distance - b.distance);
  return groups.map((group, i) => {
    const radius =
      maxRadius * (0.34 + 0.66 * Math.sqrt(group.points.length / maxCount));
    return { ...group, ...cells[i], radius };
  });
}

// Rotate around the map normal, then tilt around the horizontal axis. Project
// both the grid and the point clouds with the same perspective transform.
export function makeProjection(camera, width, height, is3d) {
  const yaw = is3d ? camera.yaw : 0;
  const tilt = is3d ? camera.tilt : 0;
  const cy = Math.cos(yaw);
  const sy = Math.sin(yaw);
  const ct = Math.cos(tilt);
  const st = Math.sin(tilt);
  const distance = Math.max(width, height) * 2;
  return (x, y, z = 0) => {
    const across = cy * x - sy * y;
    const along = sy * x + cy * y;
    const scale =
      (camera.zoom * distance) / (distance - along * st - (is3d ? z * ct : 0));
    return {
      x: width / 2 + camera.left + across * scale,
      y: height / 2 + camera.top + (along * ct - z * st) * scale,
      scale,
    };
  };
}

export function projectGroup(group, project) {
  const { x, y, radius } = group;
  const center = project(x, y, group.z ?? 0);
  return {
    ...group,
    ...center,
    radius: radius * center.scale,
    points: group.points.map((p) => ({
      ...p,
      ...(group.spatial
        ? project(
            (p.x - group.center[0]) * group.factor,
            (p.y - group.center[1]) * group.factor,
            (p.z - group.center[2]) * group.factor,
          )
        : project(x + p.x * radius, y + p.y * radius, p.z * radius)),
    })),
  };
}

// A screen-space selection is converted to IDs immediately. Zooming, resizing,
// and switching projection cannot accidentally bring new sessions into it.
export function pointsInBox(projected, from, to) {
  const left = Math.min(from.x, to.x);
  const top = Math.min(from.y, to.y);
  const right = Math.max(from.x, to.x);
  const bottom = Math.max(from.y, to.y);
  return new Set(
    projected.flatMap((group) =>
      group.points
        .filter(
          (p) => p.x >= left && p.x <= right && p.y >= top && p.y <= bottom,
        )
        .map((p) => p.id),
    ),
  );
}

const count = (n) => (Number.isFinite(n) ? n : null);

// The map's own facts about a cluster, as the server sends them: exact
// sizes and outcome mixes (the dots are a sample), last week's size, flags
// (new, sorting, hidden, merged), the day it started, its failing parts,
// the region of a behaviour, the lobes of a feeling and its links.
function clusterFacts(cluster) {
  return {
    shortName: cluster.short_name || cluster.name || "Other",
    size: count(cluster.size),
    prevSize: count(cluster.prev_size),
    share: count(cluster.share),
    outcomeMix: cluster.outcome_mix ?? null,
    quiet: count(cluster.quiet),
    flags: cluster.flags ?? {},
    since: cluster.since ?? null,
    // The halo's radius in the map's own units, as its failing parts'
    // radii are given.
    worldRadius: Number.isFinite(cluster.radius) ? cluster.radius : null,
    lobes: cluster.lobes ?? [],
    parts: cluster.parts ?? [],
    region: cluster.region ?? null,
    links: cluster.links ?? [],
    neighbors: cluster.neighbors ?? [],
    mergedInto: cluster.merged_into ?? null,
    subtopics: cluster.subtopics ?? [],
  };
}

// Live layouts carry actual server coordinates, unlike report assignments.
// Translate and uniformly scale the entire cloud once per viewport. No
// packing, per-cluster normalization, simulated depth or jitter is applied.
export function semanticCloud(
  payload,
  days = 7,
  basic = false,
  behaviours = [],
) {
  // Every day the server sends is kept (14, both weeks), so the scrubber
  // can move the week drawn; `days` is the window drawn first, ending on
  // the last day, and `total` counts the dots in it. Dots the hub's filters
  // leave out are kept apart (`faded`), to be drawn faded where they sit.
  const dates = payload?.meta?.days ?? [];
  const first = new Set(dates.slice(-days));
  const seen = new Set();
  const faded = new Map();
  let total = 0;
  const byCluster = new Map();
  const actions = new Map(behaviours.map((item) => [item.id, item.name]));
  const groups = [];
  // What the AI did is map-only: its groups have no topic page to open.
  const lens = payload?.meta?.lens ?? null;
  const pages = lens !== "did";
  for (const cluster of payload?.clusters ?? []) {
    if (!cluster.id || byCluster.has(cluster.id)) continue;
    const group = {
      spatial: true,
      topic: {
        id: cluster.id,
        topic_id: pages ? cluster.topic_id ?? null : null,
        lens,
        name: cluster.name || "Other",
        words:
          cluster.kind === "emerging" && isWordList(cluster.name ?? "")
            ? cluster.name
            : null,
        chips: cluster.kind === "emerging" ? ["new"] : [],
        emerging: cluster.emerging ?? null,
        sampled: true,
        basic,
        kind: cluster.kind,
        ...clusterFacts(cluster),
      },
      // The server names colours data-1…data-8 (1 is violet, kept for new
      // groups, and 8 grey, for Other); the palette counts from 0.
      index:
        Number.isInteger(cluster.color_index) && cluster.color_index >= 1
          ? cluster.color_index - 1
          : groups.length,
      points: [],
      children: new Map(
        (cluster.subtopics ?? []).map((item) => [item.id, item]),
      ),
      lobes: new Map((cluster.lobes ?? []).map((item) => [item.id, item])),
    };
    groups.push(group);
    byCluster.set(cluster.id, group);
  }
  for (const p of payload?.points ?? []) {
    const g = byCluster.get(p.cluster_id);
    if (
      !g ||
      !p.id ||
      seen.has(p.id) ||
      ![p.x, p.y, p.z].every(Number.isFinite)
    )
      continue;
    const day = dates[p.day];
    if (!day) continue;
    seen.add(p.id);
    let into = g.points;
    if (p.matches === false) {
      if (!faded.has(g.topic.id)) faded.set(g.topic.id, []);
      into = faded.get(g.topic.id);
    } else if (first.has(day)) total += 1;
    into.push({
      id: p.id,
      source: g.topic,
      attrs: p.attrs ?? {},
      behaviour: basic ? undefined : actions.get(p.links?.did),
      x: p.x,
      y: p.y,
      z: p.z,
      day,
      // Its own date, as its card names it: its day of the 14 runs from
      // the read's hour, so it can hold the end of the date before.
      date: p.date || day,
      // Placed by its neighbours since the nightly layout: drawn hollow.
      placed: Boolean(p.placed),
      lobeId: p.lobe_id ?? null,
      sessions: count(p.sessions),
      links: p.links ?? {},
      feeling: p.feeling || null,
      topicId: p.topic_id ?? null,
      label: p.summary || "",
      outcome:
        !basic &&
        ["resolved", "partial", "escalated", "unresolved"].includes(p.outcome)
          ? p.outcome
          : "unclear",
      sentiment: basic
        ? "unclear"
        : {
            satisfied: "positive",
            neutral: "neutral",
            confused: "negative",
            frustrated: "negative",
          }[p.feeling] ?? "unclear",
      subtopic:
        g.children.get(p.sub_topic_id) ?? g.lobes.get(p.lobe_id) ?? null,
    });
  }
  return {
    spatial: true,
    // A group the filters leave no dot of stays, to fade where it sits.
    groups: groups.filter((g) => g.points.length || faded.has(g.topic.id)),
    total,
    days: dates,
    window: Math.max(1, Math.min(dates.length, days)),
    faded,
    meta: payload?.meta ?? {},
    lens: payload?.meta?.lens ?? null,
    refreshedAt: payload?.refreshed_at ?? null,
    // The layout drawn: a group's explain read is kept per layout.
    layoutVersion: payload?.layout_version ?? null,
  };
}

// How far the islands' one scale is raised, at most, to hold their dots.
const ISLAND_FIT_MAX = 2;

function layoutCloud(groups, width, height, focus) {
  // A topic page's own dots fill its map: its neighbours are there for where
  // they sit, and run off the edge. Those of every day, so that moving the week
  // does not move the map.
  const own = groups.find((g) => focus && g.topic.id === focus)?.points ?? [];
  const all = own.length ? own : groups.flatMap((g) => g.points);
  const center = ["x", "y", "z"].map((axis) => {
    const values = all.map((p) => p[axis]);
    return (Math.min(...values) + Math.max(...values)) / 2;
  });
  // One factor for every axis, the largest that fits the cloud's width and
  // depth into the frame (a wide frame shows a wide map at full width).
  const reach = (axis, i) => {
    let most = 0;
    for (const p of all) most = Math.max(most, Math.abs(p[axis] - center[i]));
    return most || 1;
  };
  const wide = reach("x", 0);
  const deep = reach("y", 1);
  const factor = Math.max(
    1 / wide,
    Math.min((width * 0.44) / wide, (height * 0.38) / deep),
  );
  const laid = groups.map((g) => {
    const mean = (axis) =>
      g.points.reduce((s, p) => s + p[axis], 0) / g.points.length;
    const x = (mean("x") - center[0]) * factor,
      y = (mean("y") - center[1]) * factor;
    const z = (mean("z") - center[2]) * factor;
    const r2 = g.points.reduce(
      (s, p) =>
        s +
        ((p.x - center[0]) * factor - x) ** 2 +
        ((p.y - center[1]) * factor - y) ** 2,
      0,
    );
    const spread = Math.sqrt(r2 / g.points.length) * 1.25;
    return { ...g, x, y, z, center, factor, radius: spread };
  });
  // A suggestion's island is as big as its share, on one scale for every
  // island (the server's radius), so a bigger island always reads bigger;
  // that scale is raised as far as the widest-spread island needs, so each
  // ring still holds its dots.
  const islands = laid.filter(
    (g) => g.topic?.kind === "emerging" && g.topic?.worldRadius > 0,
  );
  // At most ISLAND_FIT_MAX, so one island's scattered dots can't blow up
  // every ring.
  const fit = Math.min(
    ISLAND_FIT_MAX,
    Math.max(
      1,
      ...islands.map((g) => g.radius / (g.topic.worldRadius * factor)),
    ),
  );
  return laid.map((g) => ({
    ...g,
    radius: Math.max(
      8,
      islands.includes(g) ? g.topic.worldRadius * factor * fit : g.radius,
    ),
  }));
}
