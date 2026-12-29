// Skill filters in the dashboard widget editor: the SKILL fields a widget can
// filter on, how a saved SKILL predicate is restored and written back, and the
// project and time window that bound the server-suggested values.
import { OBSERVE_SKILL_COPY as SKILL_COPY } from "src/sections/projects/LLMTracing/skillFilters";

import {
  getDateRange,
  parseDashboardInstant as parseInstant,
} from "./dashboardDateRange";

const COPY = SKILL_COPY.widget;

/**
 * `id` is the editor identity, `field` the filter-values lookup field, and
 * `column` the SKILL column a chosen value is saved under.
 */
export const dashboardSkillFields = [
  {
    id: "skill",
    name: COPY.skill,
    field: "skill.name",
    column: "skill.id",
  },
  {
    id: "skill_version",
    name: COPY.skillVersion,
    field: "skill.version_id",
    column: "skill.version_id",
  },
  {
    id: "skill_agent",
    name: COPY.skillAgent,
    field: "skill.agent",
    column: "skill.agent",
  },
];

const SKILL_FIELD_BY_ID = new Map(
  dashboardSkillFields.map((entry) => [entry.id, entry]),
);

// Saved SKILL predicates are memberships (`equals`, `in`) or their negations.
const NEGATED_MEMBERSHIP = new Set(["not_equals", "not_in"]);
const SAVED_MEMBERSHIP = new Set(["equals", "in", ...NEGATED_MEMBERSHIP]);

const SKILL_METRIC_SOURCES = new Set(["traces", "both", "all"]);
const SKILL_METRIC_TYPES = new Set([
  "system",
  "system_metric",
  "custom_attribute",
]);

/** Skill predicates apply only to trace-backed system and attribute metrics. */
export function supportsDashboardSkillFilter(metric) {
  return Boolean(
    metric &&
      SKILL_METRIC_SOURCES.has(metric.source) &&
      SKILL_METRIC_TYPES.has(metric.type),
  );
}

/**
 * The load result ("loaded" or "failed") that every targeted metric reads
 * under, or null when they differ. A global filter is applied alongside each
 * metric's own filters, so one values lookup can serve it only when all the
 * targets agree. `replacing` is the filter being swapped out, if any.
 */
export function dashboardSkillLoadResult(
  filters,
  metrics,
  metricIndex,
  group = 0,
  replacing = null,
) {
  const scoped = metricIndex != null ? [metrics[metricIndex]] : metrics;
  const outcomes = new Set();
  scoped.forEach((metric) => {
    const pinned = filters
      .concat(metric?.filters ?? [])
      .filter(
        (f) =>
          f !== replacing &&
          f.type === "skill" &&
          f.id === "skill.load_result" &&
          (f.group ?? 0) === group,
      );
    if (pinned.length === 0) outcomes.add("loaded");
    pinned.forEach((f) => outcomes.add(f.value[0]));
  });
  if (outcomes.size !== 1) return null;
  const [outcome] = outcomes;
  return outcome === "loaded" || outcome === "failed" ? outcome : null;
}

/**
 * The SKILL column a value picked for `id` is saved under. Null when the
 * targets' load result cannot back such a value; undefined for an `id` that
 * is not a skill field.
 */
export function skillSelectionColumn(id, loadResult) {
  if (!loadResult) return null;
  if (loadResult === "failed") {
    // A failed load records the name that was asked for, never a verified
    // catalog id, and it resolved no version.
    if (id === "skill") return "skill.name";
    if (id === "skill_version") return null;
  }
  return SKILL_FIELD_BY_ID.get(id)?.column;
}

const membershipOperator = (label, value) => ({ label, value, multi: true });
// Only catalog identities (a skill id or a version id) can be negated.
const NEGATABLE_SKILL_IDS = new Set(["skill", "skill_version"]);

export function dashboardSkillOperators(id, column) {
  const operators = [membershipOperator("Is", "contains")];
  if (NEGATABLE_SKILL_IDS.has(id) && column !== "skill.name") {
    operators.push(membershipOperator("Is not", "not_contains"));
  }
  return operators;
}

const inSameGroup = (a, b) => (a.group ?? 0) === (b.group ?? 0);

export function skillFilterEditorOperators(filter, siblings) {
  if (filter.requiresReselection) {
    // A held saved predicate keeps its operator until new values are picked.
    return [membershipOperator("Saved condition", filter.operator)];
  }
  const offered = dashboardSkillOperators(filter.id, filter.column);
  if (filter.column !== "skill.id" || filter.operator === "not_contains") {
    return offered;
  }
  // Every filter list is validated on its own. A numbered version predicate
  // needs a positive skill identity in the same list and group: a negated id,
  // or an identity in another group or list, does not count.
  const peers = siblings.filter(
    (other) =>
      other !== filter &&
      other.type === "skill" &&
      other.value?.length > 0 &&
      inSameGroup(other, filter),
  );
  const pinsVersion = peers.some((other) => other.column === "skill.version");
  const keepsIdentity = peers.some(
    (other) =>
      (other.column === "skill.id" || other.column === "skill.name") &&
      other.operator !== "not_contains",
  );
  return pinsVersion && !keepsIdentity
    ? offered.filter((operator) => operator.value !== "not_contains")
    : offered;
}

export function restoreDashboardSkillFilter(item, legacyField) {
  const { column_id: column, group, filter_config: config } = item;
  const definition =
    legacyField ||
    dashboardSkillFields.find(
      (entry) => entry.column === column || entry.field === column,
    );
  const operands = Array.isArray(config.filter_value)
    ? config.filter_value
    : [config.filter_value];
  const restored = {
    id: definition?.id ?? column,
    name: definition?.name ?? "Skill filter",
    type: "skill",
    dataType: "string",
    source: "traces",
    operator: NEGATED_MEMBERSHIP.has(config.filter_op)
      ? "not_contains"
      : "contains",
    group,
    column,
    // Only values picked in the scoped picker form a SKILL membership. A
    // legacy alias, or any other saved operator (a substring match, say), is
    // held as it is until new values are picked.
    requiresReselection:
      Boolean(legacyField) || !SAVED_MEMBERSHIP.has(config.filter_op),
    value: operands,
  };
  // The saved item and operands let an unchanged membership be written back
  // exactly as it was read.
  return { ...restored, savedSkillItem: item, savedSkillValue: operands };
}

const sameMembers = (left, right) => {
  const a = new Set(left);
  const b = new Set(right);
  return a.size === b.size && [...a].every((value) => b.has(value));
};

export function buildDashboardSkillFilter(filter) {
  const saved = filter.savedSkillItem;
  const negated = filter.operator === "not_contains";
  if (
    saved &&
    negated === NEGATED_MEMBERSHIP.has(saved.filter_config.filter_op) &&
    sameMembers(filter.savedSkillValue, filter.value)
  ) {
    return saved;
  }
  const definition = SKILL_FIELD_BY_ID.get(filter.id);
  if (!definition) return saved;
  return {
    column_id: filter.column ?? definition.column,
    source: "traces",
    ...(filter.group == null ? {} : { group: filter.group }),
    filter_config: {
      col_type: "SKILL",
      filter_type: "text",
      filter_op: negated ? "not_in" : "in",
      filter_value: filter.value,
    },
  };
}

const PROJECT_PROPERTY_ID = "system_attribute:traces:project";
const UUID_PATTERN = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const isUuid = (id) => typeof id === "string" && UUID_PATTERN.test(id);
const TEXT_FILTER_TYPES = new Set(["text", "categorical"]);

// The operators that name a list and a single value, saved and in the editor.
const SAVED_OPS = { list: "in", single: "equals" };
const EDITOR_OPS = { list: "contains", single: "equal_to" };

function membershipValues(operator, operand, ops) {
  if (operator === ops.list && Array.isArray(operand)) return operand;
  if (operator === ops.single && typeof operand === "string") return [operand];
  return null;
}

/**
 * The project ids one filter allows: an array for a positive trace-project
 * predicate, undefined when the filter does not constrain the project, or
 * null when it does but cannot safely bound the read.
 */
function allowedProjectIds(filter) {
  const projectProperty = filter.registryId === PROJECT_PROPERTY_ID;
  const traceProject =
    filter.type === "system" &&
    filter.id === "project" &&
    filter.source === "traces";
  if (!traceProject) return projectProperty ? null : undefined;
  if (filter.registryId != null && !projectProperty) return null;
  if (filter.operator !== "contains" && filter.operator !== "equal_to") {
    return null;
  }
  if (filter.dataType && filter.dataType !== "string") return null;

  const saved = filter.savedItem?.filter_config;
  if (!saved) {
    return membershipValues(filter.operator, filter.value, EDITOR_OPS);
  }
  const foreignColumnType =
    Object.hasOwn(saved, "col_type") && saved.col_type !== "SYSTEM_METRIC";
  if (foreignColumnType || !TEXT_FILTER_TYPES.has(saved.filter_type)) {
    return null;
  }
  // The editor shows a saved `equals` as a one-element membership. While the
  // filter is untouched, read the saved predicate itself, so that display
  // normalisation can never repair a malformed stored constraint.
  const untouched =
    filter.value === filter.savedValue &&
    filter.operator === filter.savedOperator;
  return untouched
    ? membershipValues(saved.filter_op, saved.filter_value, SAVED_OPS)
    : membershipValues(filter.operator, filter.value, EDITOR_OPS);
}

/**
 * The one project a skill values lookup may read, or null. Only explicit,
 * positive project constraints narrow it: the widget's linked projects, the
 * global filters and the target metric's own filters must all agree on a
 * single id. Another metric's filters never narrow a global picker.
 */
export function resolveDashboardSkillProject({
  dashboard,
  dashboardId,
  workspaceId,
  projectIds,
  filters,
  metricFilters = [],
}) {
  // Read only for the dashboard that is loaded, in the current workspace.
  const loadedHere =
    Boolean(dashboardId && workspaceId) &&
    dashboard?.id === dashboardId &&
    dashboard.workspace === workspaceId;
  if (!loadedHere || !Array.isArray(projectIds)) return null;

  const allowed = projectIds.length > 0 ? [projectIds] : [];
  for (const filter of [...(filters ?? []), ...(metricFilters ?? [])]) {
    const ids = allowedProjectIds(filter);
    if (ids === null) return null;
    if (ids !== undefined) allowed.push(ids);
  }
  if (allowed.some((ids) => ids.length === 0 || !ids.every(isUuid))) {
    return null;
  }
  const common = allowed
    .map((ids) => new Set(ids.map((id) => id.toLowerCase())))
    .reduce(
      (kept, ids) =>
        kept ? new Set([...kept].filter((id) => ids.has(id))) : ids,
      null,
    );
  return common?.size === 1 ? [...common][0] : null;
}

const MINUTE_MS = 60 * 1000;
const DAY_MS = 24 * 60 * MINUTE_MS;
const MAX_LOOKUP_SPAN_MS = 30 * DAY_MS;
// A browser clock can run slightly ahead of the server's. The lookup ends
// this far behind it, so the server never receives a bound in its future.
const CLOCK_SKEW_MS = MINUTE_MS;
const ROLLING_PRESET_MS = {
  "30m": 30 * MINUTE_MS,
  "6h": 6 * 60 * MINUTE_MS,
  "7D": 7 * DAY_MS,
  "30D": 30 * DAY_MS,
};

const isoString = (ms) => new Date(ms).toISOString();

// A custom range keeps its exact wire bounds; only an end later than the
// safe end is clipped to it.
function customLookupWindow(range, safeEnd) {
  const start = parseInstant(range?.[0]);
  const requestedEnd = parseInstant(range?.[1]);
  const cap = parseInstant(safeEnd);
  if (!start || !requestedEnd || !cap) return null;
  const spanMicros = requestedEnd.micros - start.micros;
  if (spanMicros > BigInt(MAX_LOOKUP_SPAN_MS) * 1000n) return null;
  const end = requestedEnd.micros > cap.micros ? cap : requestedEnd;
  return start.micros < end.micros ? { from: start.wire, to: end.wire } : null;
}

/**
 * `{ from, to }` for the skill values lookup, or null when the dashboard's
 * time selection gives no valid window of at most 30 days. A missing or
 * invalid selection is never replaced by a default window.
 */
export function resolveDashboardSkillWindow(preset, range, now = Date.now()) {
  const safeEnd = now - CLOCK_SKEW_MS;
  if (preset === "custom") return customLookupWindow(range, safeEnd);

  let start = null;
  if (preset === "today" || preset === "yesterday") {
    // The viewer's local day, the same window the widget query covers.
    // TODO: take this window from the backend (see getDateRange).
    const day = getDateRange(preset, new Date(now));
    start = Date.parse(day.start);
    const dayEndMs = parseInstant(day.end).date.getTime();
    if (preset === "yesterday" && safeEnd > dayEndMs) {
      // Yesterday is complete: end it where the widget query's window ends.
      return { from: day.start, to: day.end };
    }
  } else if (Object.hasOwn(ROLLING_PRESET_MS, preset)) {
    start = now - ROLLING_PRESET_MS[preset];
  }
  const valid =
    start !== null && start < safeEnd && safeEnd - start <= MAX_LOOKUP_SPAN_MS;
  return valid ? { from: isoString(start), to: isoString(safeEnd) } : null;
}

/**
 * The lookup window, plus `retryAt` when the window is empty only because its
 * end is held back for clock skew (just after local midnight for Today, or a
 * custom range that starts about now): the time at which it becomes valid.
 */
export function getDashboardSkillWindowState(preset, range, now = Date.now()) {
  const state = { bounds: resolveDashboardSkillWindow(preset, range, now) };
  if (state.bounds) return state;

  let startMs = null;
  if (preset === "today") {
    startMs = Date.parse(getDateRange("today", new Date(now)).start);
  } else if (preset === "custom") {
    startMs = parseInstant(range?.[0])?.date.getTime() ?? null;
  }
  if (startMs === null) return state;
  // The safe end has to pass the start strictly, even a start with a
  // sub-millisecond part, hence the extra millisecond.
  const retryAt = startMs + CLOCK_SKEW_MS + 1;
  if (retryAt <= now || !resolveDashboardSkillWindow(preset, range, retryAt)) {
    return state;
  }
  return { ...state, retryAt };
}
