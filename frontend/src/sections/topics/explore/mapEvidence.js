import { placeMembers } from "./conversationLayout";
import { csvCell } from "./topicsCsv";
import { FLOOR_SESSIONS, MIN_CELL, WORSE_POINTS } from "./api/splitApi";
import { versionCohorts } from "./exploreModel";

export const OUTCOMES = {
  resolved: "Resolved",
  partial: "Partly",
  escalated: "Escalated",
  unresolved: "Unresolved",
  unclear: "Unclear",
};

const attributes = {
  tool_name: "Tool called",
  code_sha: "Code revision",
  service_version: "Service version",
  agent_version: "Agent version",
  model: "Model",
  model_version: "Model version",
  prompt_version: "Prompt version",
  region: "Region",
  channel: "Channel",
};

const fields = [
  { id: "behaviour", name: "What the AI did", read: (p) => p.behaviour },
  ...Object.entries(attributes).map(([id, name]) => ({
    id,
    name,
    read: (p) => p.attrs?.[id],
  })),
  {
    id: "outcome",
    name: "How it ended",
    read: (p) => (p.outcome !== "unclear" ? OUTCOMES[p.outcome] : null),
  },
  {
    id: "errors",
    name: "Execution errors",
    read: (p) =>
      Number.isFinite(p.errors)
        ? p.errors > 0
          ? "With errors"
          : "No errors"
        : null,
  },
];

export function mapValue(point, field) {
  const value = field.read(point);
  return typeof value === "string" || Number.isFinite(value)
    ? String(value).trim() || null
    : null;
}

export function mapFields(groups) {
  return fields.filter((field) =>
    groups.some((g) => g.points.some((p) => mapValue(p, field) != null)),
  );
}

// Derive one bounded legend for the full scope. Keep the colours fixed
// when the user scrubs time, rotates the map or inspects a selection.
export function mapBuckets(groups, field, max = 8) {
  const byName = new Map();
  const missing = [];
  for (const group of groups) {
    for (const p of group.points) {
      const name = mapValue(p, field);
      if (!name) {
        missing.push(p);
        continue;
      }
      if (!byName.has(name)) byName.set(name, []);
      byName.get(name).push(p);
    }
  }
  const rows = [...byName].sort(
    ([a, x], [b, y]) => y.length - x.length || a.localeCompare(b),
  );
  const capacity = max - Number(missing.length > 0);
  const limit = rows.length > capacity ? capacity - 1 : capacity;
  const top = rows.slice(0, limit);
  if (rows.length > limit)
    top.push(["Other values", rows.slice(limit).flatMap(([, pts]) => pts)]);
  if (missing.length) top.push(["Not recorded", missing]);
  return top;
}

export function mapVersions(points, dimensions) {
  if (points.length < FLOOR_SESSIONS) return [];
  const observed = versionCohorts(
    points.map((p) => ({
      time: p.day,
      facets: {
        attributes: p.attrs,
        outcome: p.outcome === "unclear" ? null : p.outcome,
      },
    })),
    dimensions.map(({ id }) => ({ key: id })),
  );
  return observed.every((v) => v.sessions >= MIN_CELL) ? observed : [];
}

// Bound categorical layouts, including projects with a revision per deploy.
// A missing observation is separate from both "Other" and a negative result.
export function regroup(groups, field) {
  if (!field) return groups;
  const rows = mapBuckets(groups, field, 14);
  return rows.map(([name, members], index) => ({
    index,
    topic: {
      id: JSON.stringify([field.id, index, name]),
      name,
      sampled: members[0].source.sampled,
      basic: members[0].source.basic,
      grouping: field.name,
    },
    // Build small lobes by the original topic. Keep each source reference
    // so even a mixed bucket can open the exact session in the right topic.
    points: placeMembers(
      members.map((point) => ({
        ...point,
        subtopic: { id: point.source.id, name: point.source.name },
      })),
    ),
  }));
}

export const isTroubled = (p) =>
  p.outcome === "unresolved" || p.outcome === "escalated";

// Rank *observed* differences, never imply causal attribution. Recalculate
// inside the selected cluster, clock and filters instead of using totals
// from the unfiltered project. Omit fields with inadequate coverage.
export function failureSplit(points, dimensions) {
  const known = points.filter((p) => p.outcome !== "unclear");
  const comparisons = [];
  for (const field of dimensions) {
    if (field.id === "outcome" || field.id === "errors") continue;
    const buckets = new Map();
    const rated = known.filter((point) => {
      const key = mapValue(point, field);
      if (!key) return false;
      if (!buckets.has(key)) buckets.set(key, []);
      buckets.get(key).push(point);
      return true;
    });
    if (
      rated.length < FLOOR_SESSIONS ||
      rated.length < known.length * 0.8 ||
      buckets.size < 2
    )
      continue;
    const total = rated.filter(isTroubled).length;
    for (const [name, members] of buckets) {
      const others = rated.length - members.length;
      if (members.length < MIN_CELL || others < MIN_CELL) continue;
      const failing = members.filter(isTroubled);
      const rate = failing.length / members.length;
      const rest = (total - failing.length) / others;
      if (rate - rest < WORSE_POINTS) continue;
      comparisons.push({
        field: field.name,
        name,
        rate,
        rest,
        n: members.length,
        others,
        failing,
        excess: (rate - rest) * members.length,
      });
    }
  }
  return comparisons.sort((a, b) => b.excess - a.excess)[0];
}

export function selectionCsv(points) {
  const rows = [
    ["Mapped sample ID", "Day (UTC)", "Source topic", "Outcome"],
    ...points.map((p) => [p.id, p.day, p.source.name, OUTCOMES[p.outcome]]),
  ];
  return rows.map((row) => row.map(csvCell).join(",")).join("\n");
}
