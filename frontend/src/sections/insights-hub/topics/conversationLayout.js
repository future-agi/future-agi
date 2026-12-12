// A point is one analysed session. Positions encode the report's category and
// subcategory assignments only. The run API does not expose embedding vectors.
import { OUTCOME_OF } from "./topicsFromUnits";

const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
const TAU = 2 * Math.PI;

const unitDay = (unit) => {
  const ms = Date.parse(unit.time ?? "");
  return Number.isFinite(ms) ? new Date(ms).toISOString().slice(0, 10) : null;
};

function pointOf(unit, subtopic) {
  const score = Number(unit.facets?.sentiment);
  return {
    id: String(unit.unit_id),
    day: unitDay(unit),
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
function placeMembers(members) {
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
  const members = new Map(topics.map((t) => [t.id, []]));
  const seen = new Set();
  units.forEach((unit) => {
    if (!unit?.unit_id || seen.has(String(unit.unit_id))) return;
    if (allowed && !allowed.has(String(unit.unit_id))) return;
    const child = taxonomy.get(unit.sub_category_id);
    const id = unit.category_id || child?.parent_id;
    if (!members.has(id)) return;
    seen.add(String(unit.unit_id));
    members.get(id).push(pointOf(unit, child?.parent_id === id ? child : null));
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

export const HOME = { yaw: 0, tilt: 0.4, zoom: 1, left: 0, top: 0 };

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
  return { ...start, zoom: Math.min(5, Math.max(0.5, start.zoom * factor)) };
}

// Fit a staggered set of cells to the actual viewport. The report's largest
// groups take the central cells. Size is relative to the largest group.
export function layoutClusters(groups, width, height) {
  const count = groups.length;
  if (!count) return [];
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
  const center = project(x, y);
  return {
    ...group,
    ...center,
    radius: radius * center.scale,
    points: group.points.map((p) => ({
      ...p,
      ...project(x + p.x * radius, y + p.y * radius, p.z * radius),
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
