import {
  FRONTMATTER_KEY_PATTERN,
  LIMITS,
  SYSTEM_LABELS,
} from "src/sections/skills/constants";

/**
 * The Skills library's filters, as the shared Filter panel, the Show select,
 * the agent picker and the chips row see them. The URL is the source of
 * truth: every control and every chip is computed from the same params with
 * readFilters, so the chips always equal what was sent. The search box
 * (`search`), sort and paging are not filters. Neither the search box text
 * nor the file-text phrase goes in the URL; the view keeps them in memory
 * and passes them in.
 */

// File-text search sends the phrase only in the JSON body of the library
// request (POST /model-hub/skills/search/), never in a URL. It is offered only
// in a build with VITE_SKILL_CONTENT_SEARCH=on.
export const contentSearchEnabled = () =>
  import.meta.env.VITE_SKILL_CONTENT_SEARCH === "on";

const UUID = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;

// Mirrors limits.clean_content_query: no control characters anywhere, then
// 3–128 characters (code points, as Python counts them) once trimmed.
export const validContentSearch = (text) => {
  if (/\p{Cc}/u.test(text)) return false;
  const size = Array.from(text.trim()).length;
  return size >= LIMITS.MIN_CONTENT_QUERY && size <= LIMITS.MAX_CONTENT_QUERY;
};

export const validLoadDays = (days) =>
  /^\d{1,2}$/.test(days) &&
  Number(days) >= 1 &&
  Number(days) <= LIMITS.MAX_NO_LOAD_DAYS;

export const validAgentId = (id) => UUID.test(id || "");

// An agent whose name is not known yet reads as a short id, never a blank.
export const agentLabel = (id, name) => name || `Agent ${id.slice(0, 8)}`;

export const validFrontmatterKey = (key) =>
  Boolean(key) &&
  key.length <= LIMITS.MAX_FRONTMATTER_KEY &&
  FRONTMATTER_KEY_PATTERN.test(key);

// The params a Show option sets; choosing one clears the others.
export const PRESET_PARAMS = [
  "label",
  "latest_test_failed",
  "regressed_after_last_label_move",
  "no_runtime_load_days",
];
// The params the Filter panel owns. Its "Clear all" removes only these.
export const PANEL_PARAMS = [
  "tag",
  ...PRESET_PARAMS,
  "frontmatter_key",
  "frontmatter_op",
  "frontmatter_value",
];
// Every filter param. The chips row's "Clear" removes all of them.
export const FILTER_PARAMS = [...PANEL_PARAMS, "used_by_agent_id"];

// The frontmatter keys the panel offers until the API can list the keys in
// use: the owner, then the portable keys.
export const FRONTMATTER_FIELDS = [
  { key: "metadata.owner", label: "Owner (metadata.owner)", chip: "Owner" },
  { key: "license", label: "License", chip: "License" },
  { key: "compatibility", label: "Compatibility", chip: "Compatibility" },
  { key: "allowed-tools", label: "Allowed tools", chip: "Allowed tools" },
];
const FM_PREFIX = "fm:";

// The panel's text operators (the Tracing set) and the API's frontmatter_op.
// "is null" means the key is missing, so "Owner is null" reads as no owner.
const TEXT_OPERATORS = [
  "in",
  "not_in",
  "contains",
  "not_contains",
  "starts_with",
  "ends_with",
  "is_null",
  "is_not_null",
];
const PANEL_TO_API_OP = {
  in: "equals",
  equals: "equals",
  not_in: "not_equals",
  not_equals: "not_equals",
  contains: "contains",
  not_contains: "not_contains",
  starts_with: "starts_with",
  ends_with: "ends_with",
  is_not_null: "is_set",
  is_null: "is_not_set",
};
const API_TO_PANEL_OP = {
  equals: "in",
  not_equals: "not_in",
  contains: "contains",
  not_contains: "not_contains",
  starts_with: "starts_with",
  ends_with: "ends_with",
  is_set: "is_not_null",
  is_not_set: "is_null",
};
const PRESENCE_OPS = ["is_set", "is_not_set"];

const frontmatterChipName = (key) =>
  FRONTMATTER_FIELDS.find((field) => field.key === key)?.chip ||
  `Frontmatter: ${key}`;

function readFrontmatter(params) {
  const key = params.get("frontmatter_key") || "";
  if (!validFrontmatterKey(key)) return null;
  const requested = params.get("frontmatter_op");
  const op = API_TO_PANEL_OP[requested] ? requested : "equals";
  if (PRESENCE_OPS.includes(op)) return { key, op };
  const value = (params.get("frontmatter_value") || "").trim();
  if (!value || value.length > LIMITS.MAX_FRONTMATTER_VALUE) return null;
  return { key, op, value };
}

/**
 * The filters a URL asks for, keeping only what the API accepts, so a
 * half-typed or stale param is neither sent nor shown. Load-based filters
 * need recorded loads, so they apply only while skill traces are on. The
 * regression check always runs against production: an old link without a
 * label gets label=production, and a link with another label drops the
 * check.
 */
export function readFilters(params, { traces = false } = {}) {
  const get = (key) => (params.get(key) || "").trim();
  const requestedLabel = get("label");
  const regressed =
    traces &&
    get("regressed_after_last_label_move") === "true" &&
    (!requestedLabel || requestedLabel === "production");
  const days = get("no_runtime_load_days");
  const agentId = get("used_by_agent_id");
  return {
    tag: get("tag"),
    label: regressed ? "production" : requestedLabel,
    frontmatter: readFrontmatter(params),
    latestTestFailed: get("latest_test_failed") === "true",
    regressed,
    noRuntimeLoadDays: traces && validLoadDays(days) ? Number(days) : null,
    agentId: validAgentId(agentId) ? agentId : "",
  };
}

export const hasFilters = (filters) =>
  Boolean(
    filters.tag ||
      filters.label ||
      filters.frontmatter ||
      filters.latestTestFailed ||
      filters.regressed ||
      filters.noRuntimeLoadDays ||
      filters.agentId,
  );

/**
 * The filter part of the list request (useSkillsList params). The file-text
 * phrase is sent only when the build allows it and it is valid.
 */
export function filterRequest(filters, content = "") {
  const { frontmatter } = filters;
  return {
    tag: filters.tag,
    label: filters.label,
    ...(frontmatter
      ? {
          frontmatterKey: frontmatter.key,
          frontmatterOp: frontmatter.op,
          ...(frontmatter.value ? { frontmatterValue: frontmatter.value } : {}),
        }
      : {}),
    ...(contentSearchEnabled() && validContentSearch(content)
      ? { contentSearch: content.trim() }
      : {}),
    ...(filters.latestTestFailed ? { latestTestFailed: true } : {}),
    ...(filters.noRuntimeLoadDays
      ? { noRuntimeLoadDays: filters.noRuntimeLoadDays }
      : {}),
    ...(filters.regressed ? { regressedAfterLastLabelMove: true } : {}),
    ...(filters.agentId ? { usedByAgentId: filters.agentId } : {}),
  };
}

// Show options. A preset's own params are its link; there is no ?show=.
export const SHOW_PRESETS = [
  { value: "all", label: "All skills", params: {} },
  { value: "production", label: "In production", params: { label: "production" } },
  {
    value: "latest_failed",
    label: "Latest test failed",
    params: { latest_test_failed: "true" },
  },
  {
    value: "worse",
    label: "Worse since the last production change",
    params: { regressed_after_last_label_move: "true", label: "production" },
    traces: true,
  },
  {
    value: "not_loaded",
    label: "Fetched, not loaded (7 days)",
    hint: "Only apps that can report loads",
    params: { no_runtime_load_days: "7" },
    traces: true,
  },
];
export const CUSTOM_SHOW = { value: "custom", label: "Custom" };

export const showPresets = (traces) =>
  SHOW_PRESETS.filter((preset) => !preset.traces || traces);

const presetOwned = (filters) =>
  [
    filters.label,
    filters.latestTestFailed,
    filters.regressed,
    filters.noRuntimeLoadDays ?? 0,
  ].join("|");

/**
 * The Show option whose params exactly match the preset-owned filters, or
 * "custom" when they match none (staging, 14 days, two presets at once).
 */
export function showValue(filters, { traces = false } = {}) {
  const owned = presetOwned(filters);
  const match = showPresets(traces).find(
    (preset) =>
      presetOwned(
        readFilters(new URLSearchParams(preset.params), { traces: true }),
      ) === owned,
  );
  return match ? match.value : CUSTOM_SHOW.value;
}

// URL changes for a Show option: its params, with the other preset-owned
// params cleared. Tag, frontmatter, agent and the file phrase stay.
export function presetParams(value) {
  const preset = SHOW_PRESETS.find((item) => item.value === value);
  if (!preset) return {};
  return {
    ...Object.fromEntries(PRESET_PARAMS.map((key) => [key, null])),
    ...preset.params,
  };
}

const textField = (id, label) => ({
  id,
  label,
  type: "text",
  multiple: false,
  operators: TEXT_OPERATORS,
});

/**
 * The Filter panel's fields. The panel only offers a fixed list, so the
 * frontmatter keys are built in; a valid key from the URL outside that list
 * gets its own field, as does a label outside production and staging.
 */
export function filterFields({ traces = false, frontmatterKey = "", label = "" } = {}) {
  const labels =
    label && !SYSTEM_LABELS.includes(label)
      ? [...SYSTEM_LABELS, label]
      : SYSTEM_LABELS;
  const extraKey =
    validFrontmatterKey(frontmatterKey) &&
    !FRONTMATTER_FIELDS.some((field) => field.key === frontmatterKey)
      ? frontmatterKey
      : null;
  return [
    {
      id: "tag",
      label: "Tag",
      type: "text",
      multiple: false,
      operators: ["in"],
    },
    {
      id: "label",
      label: "Label",
      type: "enum",
      options: labels.map((value) => ({ value, label: value })),
      operators: ["equals"],
    },
    ...FRONTMATTER_FIELDS.map((field) =>
      textField(`${FM_PREFIX}${field.key}`, field.label),
    ),
    ...(extraKey
      ? [textField(`${FM_PREFIX}${extraKey}`, `Frontmatter: ${extraKey}`)]
      : []),
    {
      id: "latest_test",
      label: "Latest test",
      type: "enum",
      options: [{ value: "failed", label: "Failed" }],
      operators: ["equals"],
    },
    ...(traces
      ? [
          {
            id: "last_production_change",
            label: "Last production change",
            type: "enum",
            options: [{ value: "worse", label: "Made it worse" }],
            operators: ["equals"],
          },
          {
            id: "not_loaded_days",
            label: "Fetched, not loaded (days)",
            type: "number",
            operators: ["equals"],
          },
        ]
      : []),
  ];
}

/**
 * Panel rows for the filters. Text rows carry their value as a string, which
 * the panel's free-text box shows as is. While the regression row is there
 * it stands in for the production label, so there is no Label row.
 */
export function filtersToRows(filters) {
  const rows = [];
  if (filters.tag)
    rows.push({
      field: "tag",
      fieldType: "string",
      operator: "in",
      value: filters.tag,
    });
  if (filters.label && !filters.regressed)
    rows.push({
      field: "label",
      fieldType: "categorical",
      operator: "equals",
      value: [filters.label],
    });
  if (filters.frontmatter) {
    const { key, op, value } = filters.frontmatter;
    rows.push({
      field: `${FM_PREFIX}${key}`,
      fieldType: "string",
      operator: API_TO_PANEL_OP[op],
      value: value ?? "",
    });
  }
  if (filters.latestTestFailed)
    rows.push({
      field: "latest_test",
      fieldType: "categorical",
      operator: "equals",
      value: ["failed"],
    });
  if (filters.regressed)
    rows.push({
      field: "last_production_change",
      fieldType: "categorical",
      operator: "equals",
      value: ["worse"],
    });
  if (filters.noRuntimeLoadDays)
    rows.push({
      field: "not_loaded_days",
      fieldType: "number",
      operator: "equals",
      value: String(filters.noRuntimeLoadDays),
    });
  return rows;
}

// A row's value may be a string or a list; the API takes one value.
const firstValue = (value) =>
  String((Array.isArray(value) ? value[0] : value) ?? "").trim();

/**
 * URL changes for the panel's rows (null when the panel is cleared). Every
 * panel-owned param is set or removed in one change. The API takes one
 * frontmatter key, operator and value, so the last frontmatter row wins and
 * earlier ones are not sent. A "Last production change" row always sends
 * label=production; picking any other Label removes that row instead.
 */
export function rowsToParams(rows, { traces = false } = {}) {
  const next = Object.fromEntries(PANEL_PARAMS.map((key) => [key, null]));
  let worse = false;
  let frontmatter = null;
  (rows || []).forEach((row) => {
    const field = row?.field || "";
    const value = firstValue(row?.value);
    if (field.startsWith(FM_PREFIX)) {
      frontmatter = {
        key: field.slice(FM_PREFIX.length),
        op: PANEL_TO_API_OP[row.operator],
        value,
      };
      return;
    }
    if (field === "tag" && value) next.tag = value;
    if (field === "label" && value) next.label = value;
    if (field === "latest_test" && value === "failed")
      next.latest_test_failed = "true";
    if (field === "last_production_change" && traces && value === "worse")
      worse = true;
    if (field === "not_loaded_days" && traces && validLoadDays(value))
      next.no_runtime_load_days = String(Number(value));
  });
  if (worse && (!next.label || next.label === "production")) {
    next.regressed_after_last_label_move = "true";
    next.label = "production";
  }
  if (
    frontmatter?.op &&
    validFrontmatterKey(frontmatter.key) &&
    (PRESENCE_OPS.includes(frontmatter.op) ||
      (frontmatter.value &&
        frontmatter.value.length <= LIMITS.MAX_FRONTMATTER_VALUE))
  ) {
    next.frontmatter_key = frontmatter.key;
    next.frontmatter_op = frontmatter.op;
    if (!PRESENCE_OPS.includes(frontmatter.op))
      next.frontmatter_value = frontmatter.value;
  }
  return next;
}

// Chip values shown in words, in the Tracing chips' fieldLabelMap shape.
export const CHIP_VALUE_LABELS = {
  latest_test: { failed: "Failed" },
  last_production_change: { worse: "Made it worse" },
};

/**
 * FilterChips items, in the Tracing extraFilters shape, for what is sent:
 * the filters, then the agent, then the file phrase. `key` says what a chip
 * removes. The file chip's tooltip leaves the phrase out, because tooltips
 * render outside the chips row's ph-no-capture wrapper.
 */
export function filterChips(filters, { content = "" } = {}) {
  const chips = [];
  const add = (key, columnId, displayName, op, value, extra = {}) =>
    chips.push({
      key,
      column_id: columnId,
      display_name: displayName,
      filter_config: { filter_type: "text", filter_op: op, filter_value: value },
      ...extra,
    });
  if (filters.tag) add("tag", "tag", "Tag", "in", [filters.tag]);
  if (filters.label && !filters.regressed)
    add("label", "label", "Label", "in", [filters.label]);
  if (filters.frontmatter) {
    const { key, op, value } = filters.frontmatter;
    add(
      "frontmatter",
      `${FM_PREFIX}${key}`,
      frontmatterChipName(key),
      API_TO_PANEL_OP[op],
      PRESENCE_OPS.includes(op) ? "" : [value],
    );
  }
  if (filters.latestTestFailed)
    add("latest_test", "latest_test", "Latest test", "in", ["failed"]);
  if (filters.regressed)
    add(
      "regressed",
      "last_production_change",
      "Last production change",
      "in",
      ["worse"],
    );
  if (filters.noRuntimeLoadDays)
    add("days", "not_loaded_days", "Fetched, not loaded (days)", "in", [
      String(filters.noRuntimeLoadDays),
    ]);
  if (filters.agentId)
    add("agent", "used_by_agent_id", "Used by", "in", [filters.agentId]);
  if (content)
    add("content", "content_search", "File text", "contains", [content], {
      tooltip: "Searches each skill's latest published version.",
    });
  return chips;
}

// URL changes for removing one chip. A frontmatter chip clears all three of
// its params; the regression chip also clears the production label it
// stands in for. The file chip lives in memory, so it changes no param.
export function chipRemovalParams(key) {
  switch (key) {
    case "tag":
      return { tag: null };
    case "label":
      return { label: null };
    case "frontmatter":
      return {
        frontmatter_key: null,
        frontmatter_op: null,
        frontmatter_value: null,
      };
    case "latest_test":
      return { latest_test_failed: null };
    case "regressed":
      return { regressed_after_last_label_move: null, label: null };
    case "days":
      return { no_runtime_load_days: null };
    case "agent":
      return { used_by_agent_id: null };
    default:
      return {};
  }
}

export const clearedFilterParams = () =>
  Object.fromEntries(FILTER_PARAMS.map((key) => [key, null]));

// Below 3 characters the box offers a hint instead of the file search.
export const termSize = (term) => Array.from(term.trim()).length;

/**
 * The no-results copy. A term names itself; a Show option on its own, or an
 * agent on its own, gets its own sentence; anything else is generic.
 */
export function noResultsCopy({
  search = "",
  filters,
  content = "",
  show = "all",
  agentName = "",
}) {
  const term = search.trim();
  const detail = "Try a different search or clear the filters.";
  const fileLine = content
    ? "File text search looks in each skill's latest published version."
    : null;
  const lines = (...items) => [...items, fileLine].filter(Boolean);
  if (term) return { title: `No skills match "${term}"`, lines: lines(detail) };
  const presetOnly =
    !content && !filters.tag && !filters.frontmatter && !filters.agentId;
  if (presetOnly && show === "latest_failed")
    return { title: "No skill's latest test failed.", lines: lines(detail) };
  if (presetOnly && show === "worse")
    return {
      title: "No skill got worse after its last production change.",
      lines: lines(detail),
    };
  if (presetOnly && show === "not_loaded")
    return {
      title:
        "Every skill fetched by an app that reports loads was loaded in the last 7 days.",
      lines: lines("Apps that can't report loads aren't counted."),
    };
  if (
    !content &&
    !filters.tag &&
    !filters.frontmatter &&
    filters.agentId &&
    show === "all"
  )
    return {
      title: `${agentName || "This agent"} doesn't use any skills yet.`,
      lines: lines(detail),
    };
  return { title: "No skills match your filters", lines: lines(detail) };
}
