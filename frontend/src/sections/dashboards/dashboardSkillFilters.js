import { OBSERVE_SKILL_COPY } from "src/sections/projects/LLMTracing/skillFilters";

import { parseDashboardInstant } from "./dashboardDateRange";

const { widget } = OBSERVE_SKILL_COPY;

// `id` is the editor identity, `field` the filter-values lookup field and
// `column` the SKILL column a chosen value is saved under.
export const dashboardSkillFields = [
  { id: "skill", name: widget.skill, field: "skill.name", column: "skill.id" },
  {
    id: "skill_version",
    name: widget.skillVersion,
    field: "skill.version_id",
    column: "skill.version_id",
  },
  {
    id: "skill_agent",
    name: widget.skillAgent,
    field: "skill.agent",
    column: "skill.agent",
  },
];

const NEGATIVE_OPS = ["not_equals", "not_in"];
const MEMBERSHIP_OPS = ["equals", "in", ...NEGATIVE_OPS];

export function supportsDashboardSkillFilter(metric) {
  return (
    ["traces", "both", "all"].includes(metric?.source) &&
    ["system", "system_metric", "custom_attribute"].includes(metric.type)
  );
}

// Global predicates are applied alongside each metric's own predicates. A
// global picker can only use one values query if every target agrees.
export function dashboardSkillLoadResult(
  filters,
  metrics,
  metricIndex,
  group = 0,
  replacing = null,
) {
  const targets = metricIndex == null ? metrics : [metrics[metricIndex]];
  const results = new Set();
  for (const metric of targets) {
    const matching = [...filters, ...(metric?.filters || [])].filter(
      (f) =>
        f !== replacing &&
        f.type === "skill" &&
        f.id === "skill.load_result" &&
        (f.group ?? 0) === group,
    );
    if (!matching.length) results.add("loaded");
    for (const f of matching) results.add(f.value[0]);
  }
  const [result] = results;
  return results.size === 1 && ["loaded", "failed"].includes(result)
    ? result
    : null;
}

export function skillSelectionColumn(id, loadResult) {
  if (!loadResult || (id === "skill_version" && loadResult === "failed")) {
    return null;
  }
  // Failed loads report the requested name, not a verified catalog id.
  if (id === "skill" && loadResult === "failed") return "skill.name";
  return dashboardSkillFields.find((field) => field.id === id)?.column;
}

export function dashboardSkillOperators(id, column) {
  const is = { label: "Is", value: "contains", multi: true };
  return column !== "skill.name" && ["skill", "skill_version"].includes(id)
    ? [is, { label: "Is not", value: "not_contains", multi: true }]
    : [is];
}

export function skillFilterEditorOperators(filter, siblings) {
  if (filter.requiresReselection) {
    // The saved condition stays as it is until new values are chosen.
    return [{ label: "Saved condition", value: filter.operator, multi: true }];
  }
  const operators = dashboardSkillOperators(filter.id, filter.column);
  if (filter.column !== "skill.id" || filter.operator === "not_contains") {
    return operators;
  }

  // Each filter list is validated separately. A numbered version cannot rely
  // on a negative ID, a system alias, or an identity in another group/list.
  const others = siblings.filter(
    (f) =>
      f !== filter &&
      f.type === "skill" &&
      f.value.length &&
      (f.group ?? 0) === (filter.group ?? 0),
  );
  const hasVersion = others.some((f) => f.column === "skill.version");
  const hasIdentity = others.some(
    (f) =>
      ["skill.id", "skill.name"].includes(f.column) &&
      f.operator !== "not_contains",
  );
  return hasVersion && !hasIdentity
    ? operators.filter((op) => op.value !== "not_contains")
    : operators;
}

export function restoreDashboardSkillFilter(item, legacyField) {
  const config = item.filter_config;
  const definition =
    legacyField ||
    dashboardSkillFields.find(
      ({ column, field }) =>
        column === item.column_id || field === item.column_id,
    );
  // Distinguish stored operands from values explicitly chosen in the scoped
  // picker. A system alias (or a substring) is not a SKILL membership.
  const requiresReselection =
    Boolean(legacyField) || !MEMBERSHIP_OPS.includes(config.filter_op);
  const value = Array.isArray(config.filter_value)
    ? config.filter_value
    : [config.filter_value];
  return {
    id: definition?.id ?? item.column_id,
    name: definition?.name ?? "Skill filter",
    type: "skill",
    dataType: "string",
    source: "traces",
    operator: NEGATIVE_OPS.includes(config.filter_op)
      ? "not_contains"
      : "contains",
    group: item.group,
    column: item.column_id,
    requiresReselection,
    value,
    savedSkillItem: item,
    savedSkillValue: value,
  };
}

export function buildDashboardSkillFilter(filter) {
  const original = filter.savedSkillItem;
  const negative = filter.operator === "not_contains";
  // An unchanged membership is written back exactly as it was saved.
  if (
    original &&
    negative === NEGATIVE_OPS.includes(original.filter_config.filter_op)
  ) {
    const saved = new Set(filter.savedSkillValue);
    const current = new Set(filter.value);
    if (
      saved.size === current.size &&
      [...current].every((v) => saved.has(v))
    ) {
      return original;
    }
  }
  const definition = dashboardSkillFields.find(({ id }) => id === filter.id);
  if (!definition) return original;
  return {
    column_id: filter.column ?? definition.column,
    source: "traces",
    ...(filter.group != null && { group: filter.group }),
    filter_config: {
      col_type: "SKILL",
      filter_type: "text",
      filter_op: negative ? "not_in" : "in",
      filter_value: filter.value,
    },
  };
}

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const PROJECT_REGISTRY_ID = "system_attribute:traces:project";

// Only explicit, positive project constraints bound a runtime read. Per-metric
// filters belong to their owner; they never narrow the global picker.
export function resolveDashboardSkillProject({
  dashboard,
  dashboardId,
  workspaceId,
  projectIds,
  filters,
  metricFilters = [],
}) {
  if (
    !dashboardId ||
    dashboard?.id !== dashboardId ||
    !workspaceId ||
    dashboard.workspace !== workspaceId ||
    !Array.isArray(projectIds)
  ) {
    return null;
  }
  const constraints = projectIds.length ? [projectIds] : [];
  for (const filter of [...filters, ...metricFilters]) {
    const registeredProject = filter.registryId === PROJECT_REGISTRY_ID;
    if (
      filter.type !== "system" ||
      filter.id !== "project" ||
      filter.source !== "traces"
    ) {
      if (registeredProject) return null;
      continue;
    }
    if (filter.registryId != null && !registeredProject) return null;
    if (!["contains", "equal_to"].includes(filter.operator)) return null;
    if (filter.dataType && filter.dataType !== "string") return null;
    // Hydration turns equals into a one-element membership in the editor.
    // Never let that normalization repair a malformed persisted constraint.
    const config = filter.savedItem?.filter_config;
    if (
      config &&
      ((Object.hasOwn(config, "col_type") &&
        config.col_type !== "SYSTEM_METRIC") ||
        !["text", "categorical"].includes(config.filter_type))
    ) {
      return null;
    }
    const untouched =
      config &&
      filter.value === filter.savedValue &&
      filter.operator === filter.savedOperator;
    if (untouched) {
      if (config.filter_op === "in" && Array.isArray(config.filter_value)) {
        constraints.push(config.filter_value);
      } else if (
        config.filter_op === "equals" &&
        typeof config.filter_value === "string"
      ) {
        constraints.push([config.filter_value]);
      } else {
        return null;
      }
    } else if (filter.operator === "contains" && Array.isArray(filter.value)) {
      constraints.push(filter.value);
    } else if (
      filter.operator === "equal_to" &&
      typeof filter.value === "string"
    ) {
      constraints.push([filter.value]);
    } else {
      return null;
    }
  }
  let candidates;
  for (const values of constraints) {
    if (
      !values.length ||
      values.some((id) => typeof id !== "string" || !uuid.test(id))
    ) {
      return null;
    }
    const ids = new Set(values.map((id) => id.toLowerCase()));
    candidates = candidates
      ? new Set([...candidates].filter((id) => ids.has(id)))
      : ids;
  }
  return candidates?.size === 1 ? [...candidates][0] : null;
}

const day = 86_400_000;
const durations = {
  "30m": 1_800_000,
  "6h": day / 4,
  "7D": 7 * day,
  "30D": 30 * day,
};
const utcMidnight = (now) => new Date(now).setUTCHours(0, 0, 0, 0);

// Leave room for a browser clock that is slightly ahead of the server.
const clockSkewMarginMs = 60_000;

/**
 * `{ from, to }` for the skill value lookup, or null when the dashboard time
 * selection has no valid window of up to 30 days. Never substitutes a default.
 */
export function resolveDashboardSkillWindow(preset, range, now = Date.now()) {
  const end = now - clockSkewMarginMs;
  let start;
  if (preset === "custom") {
    const from = parseDashboardInstant(range?.[0]);
    const requested = parseDashboardInstant(range?.[1]);
    const cap = parseDashboardInstant(end);
    if (
      !from ||
      !requested ||
      !cap ||
      requested.micros - from.micros > BigInt(30 * day) * 1000n
    ) {
      return null;
    }
    const to = requested.micros > cap.micros ? cap : requested;
    return from.micros < to.micros ? { from: from.wire, to: to.wire } : null;
  } else if (preset === "today" || preset === "yesterday") {
    const midnight = utcMidnight(now);
    start = preset === "today" ? midnight : midnight - day;
    if (preset === "yesterday" && end >= midnight) {
      // The dashboard query builder ends yesterday at 23:59:59.999999 UTC.
      return {
        from: new Date(start).toISOString(),
        to: new Date(midnight - 1).toISOString().replace(".999Z", ".999999Z"),
      };
    }
  } else {
    start = now - durations[preset];
  }
  if (!(start < end && end - start <= 30 * day)) return null;
  return {
    from: new Date(start).toISOString(),
    to: new Date(end).toISOString(),
  };
}

/**
 * The lookup window plus, when the window is empty only because its end is
 * held back for clock skew (just after midnight, or a custom range that
 * starts now), the time it becomes valid.
 */
export function getDashboardSkillWindowState(preset, range, now = Date.now()) {
  const bounds = resolveDashboardSkillWindow(preset, range, now);
  if (bounds) return { bounds };

  let start;
  if (preset === "today") start = utcMidnight(now);
  if (preset === "custom") {
    start = parseDashboardInstant(range?.[0])?.date.getTime();
  }
  if (start == null) return { bounds };

  // The safe end must be strictly after the start, even for a fractional ms.
  // Only schedule a wake-up if clipping is the reason the range was empty.
  const retryAt = start + clockSkewMarginMs + 1;
  return retryAt > now && resolveDashboardSkillWindow(preset, range, retryAt)
    ? { bounds, retryAt }
    : { bounds };
}
