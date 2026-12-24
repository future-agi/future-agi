import axios, { endpoints } from "src/utils/axios";
import {
  FIELD_TYPE_ALIASES,
  LIST_FILTER_OPS,
} from "src/api/contracts/filter-contract.generated";
import { splitScopeFilters } from "src/sections/projects/LLMTracing/InstantEval/instantEvalUnits";
import { LiveTaskUnchecked } from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";

const PREFIX = "Instant eval (live)";
const PAGE_SIZE = 50;
const MAX_PAGES = 20;
export const UNIT = "sessions";
export const liveTaskName = (question) =>
  `${PREFIX} · ${question}`.slice(0, 255);

const isObject = (value) =>
  value != null && typeof value === "object" && !Array.isArray(value);

export const sessionPredicates = (scopeFilters) =>
  splitScopeFilters(scopeFilters ?? []).filters;

// The server binds "My annotations" to the task's creator. An existing
// binding must belong to that same person before it is removed for creation.
function liveFilters(scopeFilters, userId) {
  return sessionPredicates(scopeFilters).map((item) => {
    if (item?.column_id !== "my_annotations") return item;
    if (userId == null || !isObject(item.filter_config))
      throw new LiveTaskUnchecked();
    const { user_id: bound, ...config } = item.filter_config;
    if (bound != null && String(bound) !== String(userId))
      throw new LiveTaskUnchecked(
        "This report filters on another person's annotations. Choose your own annotations to watch new sessions.",
      );
    return { ...item, filter_config: config };
  });
}

// The task list contains the server's normalized predicates. Apply its type
// aliases, UUID-list expansion and principal binding to the report predicates.
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
function storedFilter(item, userId) {
  const config = item?.filter_config;
  if (!isObject(config)) return item;
  const raw = String(config.filter_type ?? "").toLowerCase();
  const type =
    config.col_type === "SPAN_ATTRIBUTE" &&
    raw === "json" &&
    isObject(config.filter_value)
      ? "map"
      : FIELD_TYPE_ALIASES[raw] || raw;
  const saved = { ...config, filter_type: type };
  if (item.column_id === "my_annotations") saved.user_id = String(userId);
  if (
    type === "text" &&
    config.attribute_value_types == null &&
    LIST_FILTER_OPS.includes(config.filter_op) &&
    Array.isArray(config.filter_value)
  ) {
    saved.filter_value = config.filter_value.flatMap((value) => {
      if (typeof value !== "string" || !value.includes(",")) return [value];
      const ids = value
        .split(",")
        .map((id) => id.trim())
        .filter(Boolean);
      return ids.length && ids.every((id) => UUID.test(id)) ? ids : [value];
    });
  }
  return { ...item, filter_config: saved };
}

const canonical = (value) => {
  if (Array.isArray(value)) return value.map(canonical);
  if (!isObject(value)) return value;
  return Object.fromEntries(
    Object.keys(value)
      .sort()
      .map((key) => [key, canonical(value[key])]),
  );
};
const filtersKey = (filters) =>
  JSON.stringify(filters.map((item) => JSON.stringify(canonical(item))).sort());

function sameScope(task, projectId, wanted) {
  const applied = task.filters_applied ?? {};
  if (!isObject(applied)) return false;
  if (
    applied.project_id &&
    String(applied.project_id).toLowerCase() !== String(projectId).toLowerCase()
  )
    return false;
  const filters = applied.filters ?? [];
  if (!Array.isArray(filters) || filtersKey(filters) !== wanted) return false;
  return Object.entries(applied).every(
    ([key, value]) =>
      ["project_id", "filters", "date_range", "date_preset"].includes(key) ||
      value == null ||
      (Array.isArray(value) && value.length === 0),
  );
}

// Before the first run only the question is known. After that run, its
// saved evaluator names identify the task even if its display name differs.
// With `prefix` instead of a question, any task whose question starts with
// it matches: a topic's eval whose "Passes when" was edited is still found.
export async function findSessionTask({
  projectId,
  question,
  prefix,
  items,
  scopeFilters,
  userId,
  signal,
}) {
  const filters = liveFilters(scopeFilters, userId);
  const wanted = filtersKey(filters.map((item) => storedFilter(item, userId)));
  const names = items && new Set(items.map((item) => item.name));
  if (names && (!names.size || [...names].some((name) => !name)))
    throw new LiveTaskUnchecked();
  const name = names ? PREFIX : liveTaskName(prefix ?? question);
  const matches = (taskName) => {
    const saved = String(taskName ?? "").toLowerCase();
    return prefix == null
      ? saved === name.toLowerCase()
      : saved.startsWith(name.toLowerCase());
  };
  let paused = null;
  for (let page = 0; page < MAX_PAGES; page += 1) {
    // eslint-disable-next-line no-await-in-loop
    const response = await axios.get(endpoints.project.getEvalTaskList(), {
      params: {
        project_id: projectId,
        name,
        page_number: page,
        page_size: PAGE_SIZE,
      },
      signal,
    });
    const rows = response?.data?.result?.table;
    if (!Array.isArray(rows)) throw new LiveTaskUnchecked();
    for (const task of rows) {
      if (
        !task?.id ||
        task.run_type !== "continuous" ||
        task.row_type !== UNIT ||
        ["deleted", "failed"].includes(task.status) ||
        (task.sampling_rate !== 100 && task.sampling_rate !== null) ||
        (task.sampling_policy != null &&
          Object.keys(task.sampling_policy).length) ||
        !sameScope(task, projectId, wanted)
      )
        continue;
      if (names) {
        const evals = task.evals_applied;
        if (
          !Array.isArray(evals) ||
          evals.length !== names.size ||
          ![...names].every((item) => evals.includes(item))
        )
          continue;
      } else if (!matches(task.name)) continue;
      if (task.status === "running" || task.status === "pending") return task;
      paused ??= task;
    }
    if (rows.length < PAGE_SIZE) return paused;
  }
  throw new LiveTaskUnchecked();
}

// The create endpoint serializes concurrent requests and returns the
// existing task's status when another client already saved the same watch.
export async function createSessionTask({
  projectId,
  items,
  scopeFilters,
  userId,
}) {
  const filters = liveFilters(scopeFilters, userId);
  if (
    !items?.length ||
    items.some((item) => !item.configId || item.unit !== UNIT)
  )
    throw new LiveTaskUnchecked();
  const response = await axios.post(endpoints.project.createEvalTask(), {
    name: liveTaskName(items[0].question),
    project: projectId,
    evals: items.map((item) => item.configId),
    filters: filters.length ? { filters } : {},
    run_type: "continuous",
    row_type: UNIT,
    sampling_rate: 100,
    reuse_existing: true,
  });
  if (response?.data?.status !== true) return undefined;
  const saved = response.data.result;
  return { id: saved?.id, matchedStatus: saved?.matched_status };
}
