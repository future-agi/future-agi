import {
  FRONTMATTER_KEY_PATTERN,
  LIMITS,
  SYSTEM_LABELS,
} from "src/sections/skills/constants";

/**
 * Pure functions behind the library toolbar. Every filter lives in the page's
 * query string; readFilters validates it into a filters object, and the list
 * request, the Show value, the panel rows and the chips are all computed from
 * that one object, so no chip can name a filter the request leaves out.
 * Sorting, paging and the search box text belong to the view, not to this
 * file. Neither the search box text nor the file-text phrase goes in the URL;
 * the view keeps them in memory and passes them in, the phrase to the
 * functions that take `content`.
 */

// File-text search sends the phrase only in the JSON body of the library
// request (POST /model-hub/skills/search/), never in a URL. It is offered only
// in a build with VITE_SKILL_CONTENT_SEARCH=on.
export const contentSearchEnabled = () =>
  import.meta.env.VITE_SKILL_CONTENT_SEARCH === "on";

const PRODUCTION = "production";
// Panel field ids and chip columns for frontmatter keys start with this.
const FM_PREFIX = "fm:";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CONTROL_CHARACTER = /\p{Cc}/u;
const LOAD_DAYS = /^[0-9]{1,2}$/;

// A term's length as the server measures it: trimmed, in code points.
export const termSize = (term) => Array.from(term.trim()).length;

// Same rule as the server's clean_content_query: a Cc character anywhere
// fails, then the trimmed length must fall within the content-query limits.
export const validContentSearch = (text) => {
  if (typeof text !== "string" || CONTROL_CHARACTER.test(text)) return false;
  const size = termSize(text);
  return LIMITS.MIN_CONTENT_QUERY <= size && size <= LIMITS.MAX_CONTENT_QUERY;
};

const inLoadWindow = (count) => count >= 1 && count <= LIMITS.MAX_NO_LOAD_DAYS;

// One or two digits, inside the server's no_runtime_load_days range.
export const validLoadDays = (days) =>
  LOAD_DAYS.test(String(days ?? "")) && inLoadWindow(Number(days));

export const validAgentId = (id) => UUID.test(id || "");

// Until the picker knows the agent's name, the first 8 characters of its id
// stand in for it.
export const agentLabel = (id, name) => name || `Agent ${id.slice(0, 8)}`;

// The server's frontmatter_key field: a RegexField with a max_length.
export const validFrontmatterKey = (key) =>
  typeof key === "string" &&
  key.length <= LIMITS.MAX_FRONTMATTER_KEY &&
  FRONTMATTER_KEY_PATTERN.test(key);

const validFrontmatterValue = (value) =>
  value.length > 0 && value.length <= LIMITS.MAX_FRONTMATTER_VALUE;

// A URL change that removes every named param.
const nullParams = (names) =>
  Object.fromEntries(names.map((name) => [name, null]));

// Query params a Show entry may write. presetParams nulls whichever of these
// the picked entry does not set.
export const PRESET_PARAMS = [
  "label",
  "latest_test_failed",
  "regressed_after_last_label_move",
  "no_runtime_load_days",
];
// The frontmatter triple; a request carries at most one.
const FRONTMATTER_FILTER_PARAMS = [
  "frontmatter_key",
  "frontmatter_op",
  "frontmatter_value",
];
// Every param rowsToParams sets or nulls. A panel change, the panel's own
// clear included, never reaches the agent param or the search box.
export const PANEL_PARAMS = [
  "tag",
  ...PRESET_PARAMS,
  ...FRONTMATTER_FILTER_PARAMS,
];
// PANEL_PARAMS plus the agent picker's param: what clearedFilterParams nulls.
export const FILTER_PARAMS = [...PANEL_PARAMS, "used_by_agent_id"];

// Display names by field id, shared by panel fields and chips.
const NAMES = {
  tag: "Tag",
  label: "Label",
  latest_test: "Latest test",
  last_production_change: "Last production change",
  not_loaded_days: "Fetched, not loaded (days)",
  used_by_agent_id: "Used by",
  content_search: "File text",
};

// Words for enum values by field id, in FilterChips' fieldLabelMap shape.
// filterFields builds the enum options from the same map.
export const CHIP_VALUE_LABELS = {
  latest_test: { failed: "Failed" },
  last_production_change: { worse: "Made it worse" },
};

const portableKey = (key, label) => ({ key, label, chip: label });

// Built-in frontmatter fields: metadata.owner, then the portable SKILL.md
// keys. `chip` is the shorter name a chip uses. No endpoint lists the keys
// skills actually use, hence a fixed list.
export const FRONTMATTER_FIELDS = [
  { key: "metadata.owner", label: "Owner (metadata.owner)", chip: "Owner" },
  portableKey("license", "License"),
  portableKey("compatibility", "Compatibility"),
  portableKey("allowed-tools", "Allowed tools"),
];
const FRONTMATTER_CHIP_NAMES = new Map(
  FRONTMATTER_FIELDS.map((field) => [field.key, field.chip]),
);
const frontmatterName = (key) =>
  FRONTMATTER_CHIP_NAMES.get(key) ?? `Frontmatter: ${key}`;

// [panel operator, frontmatter_op] pairs, in the order TraceFilterPanel lists
// its string operators. The presence pairs cross on purpose: the panel's
// "is null" asks for skills without the key, which the API calls is_not_set.
const OPERATORS = [
  ["in", "equals"],
  ["not_in", "not_equals"],
  ["contains", "contains"],
  ["not_contains", "not_contains"],
  ["starts_with", "starts_with"],
  ["ends_with", "ends_with"],
  ["is_null", "is_not_set"],
  ["is_not_null", "is_set"],
];
const TEXT_OPERATORS = OPERATORS.map(([panel]) => panel);
// Panel operator to frontmatter_op. A string row can also come back as plain
// equals or not_equals once the panel normalises it, so those map too. Maps,
// not objects, so a name like "toString" never matches.
const API_OP = new Map([
  ...OPERATORS,
  ["equals", "equals"],
  ["not_equals", "not_equals"],
]);
// frontmatter_op to the panel operator a row and a chip show.
const PANEL_OP = new Map(OPERATORS.map(([panel, api]) => [api, panel]));
const PRESENCE_OPS = new Set(["is_set", "is_not_set"]);

// The URL's frontmatter triple as { key, op, value }, with no value for a
// presence op. Null for a key the server would refuse or a value-taking op
// with no usable value. An op outside PANEL_OP falls back to equals, the
// server's own default.
function frontmatterFrom(params) {
  const key = params.get("frontmatter_key") ?? "";
  if (!validFrontmatterKey(key)) return null;
  const asked = params.get("frontmatter_op");
  const op = PANEL_OP.has(asked) ? asked : "equals";
  if (PRESENCE_OPS.has(op)) return { key, op };
  const value = (params.get("frontmatter_value") ?? "").trim();
  return validFrontmatterValue(value) ? { key, op, value } : null;
}

/**
 * Validates the query string into the filters object the rest of this file
 * works from. A value the server would refuse comes back empty, so it is
 * neither requested nor shown as a chip. Without skill traces the day count
 * and the regression flag are ignored. With them, a regression flag next to
 * no label gains label=production; next to any other label it is ignored.
 */
export function readFilters(params, { traces = false } = {}) {
  const read = (name) => (params.get(name) ?? "").trim();
  const filters = {
    tag: read("tag"),
    label: read("label"),
    frontmatter: frontmatterFrom(params),
    latestTestFailed: read("latest_test_failed") === "true",
    regressed: false,
    noRuntimeLoadDays: null,
    agentId: "",
  };
  const agentId = read("used_by_agent_id");
  if (validAgentId(agentId)) filters.agentId = agentId;
  if (!traces) return filters;
  const days = read("no_runtime_load_days");
  if (validLoadDays(days)) filters.noRuntimeLoadDays = Number(days);
  if (
    read("regressed_after_last_label_move") === "true" &&
    (filters.label === "" || filters.label === PRODUCTION)
  ) {
    filters.regressed = true;
    filters.label = PRODUCTION;
  }
  return filters;
}

const FILTER_KEYS = [
  "tag",
  "label",
  "frontmatter",
  "latestTestFailed",
  "regressed",
  "noRuntimeLoadDays",
  "agentId",
];

// Whether any field of the filters object is set.
export const hasFilters = (filters) =>
  FILTER_KEYS.some((name) => Boolean(filters[name]));

/**
 * useSkillsList arguments for the filters. tag and label are always present,
 * possibly empty; every other key is added only when its filter is set, since
 * the server rejects an empty evidence param. contentSearch needs both the
 * build flag and a phrase that validContentSearch accepts.
 */
export function filterRequest(filters, content = "") {
  const request = { tag: filters.tag, label: filters.label };
  const { frontmatter } = filters;
  if (frontmatter) {
    request.frontmatterKey = frontmatter.key;
    request.frontmatterOp = frontmatter.op;
    if (!PRESENCE_OPS.has(frontmatter.op))
      request.frontmatterValue = frontmatter.value;
  }
  if (contentSearchEnabled() && validContentSearch(content))
    request.contentSearch = content.trim();
  if (filters.latestTestFailed) request.latestTestFailed = true;
  if (filters.noRuntimeLoadDays)
    request.noRuntimeLoadDays = filters.noRuntimeLoadDays;
  if (filters.regressed) request.regressedAfterLastLabelMove = true;
  if (filters.agentId) request.usedByAgentId = filters.agentId;
  return request;
}

// Show menu entries. The URL names an entry only through the params it writes
// (showValue matches them back), so there is no show param of its own.
// Entries with `traces: true` are hidden unless skill traces are on.
export const SHOW_PRESETS = [
  { value: "all", label: "All skills", params: {} },
  {
    value: "production",
    label: "In production",
    params: { label: PRODUCTION },
  },
  {
    value: "latest_failed",
    label: "Latest test failed",
    params: { latest_test_failed: "true" },
  },
  {
    value: "worse",
    label: "Worse since the last production change",
    params: { label: PRODUCTION, regressed_after_last_label_move: "true" },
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
  SHOW_PRESETS.filter((preset) => traces || !preset.traces);

// The URL change for picking a Show entry: every PRESET_PARAMS key, set to the
// entry's value or null. Nothing outside PRESET_PARAMS is in the result, so
// the view leaves those params alone. An unknown entry changes nothing.
export function presetParams(value) {
  const preset = SHOW_PRESETS.find((item) => item.value === value);
  return preset ? { ...nullParams(PRESET_PARAMS), ...preset.params } : {};
}

// The filters' PRESET_PARAMS values in presetParams' format, for comparison.
const presetOwnedParams = (filters) => ({
  label: filters.label || null,
  latest_test_failed: filters.latestTestFailed ? "true" : null,
  regressed_after_last_label_move: filters.regressed ? "true" : null,
  no_runtime_load_days: filters.noRuntimeLoadDays
    ? String(filters.noRuntimeLoadDays)
    : null,
});

// The first visible Show entry whose presetParams equal the filters' own, key
// by key. CUSTOM_SHOW when none does, as with label=staging, a 14-day count or
// two entries' params together.
export function showValue(filters, { traces = false } = {}) {
  const owned = presetOwnedParams(filters);
  const match = showPresets(traces).find((preset) => {
    const wanted = presetParams(preset.value);
    return PRESET_PARAMS.every((name) => wanted[name] === owned[name]);
  });
  return match?.value ?? CUSTOM_SHOW.value;
}

const frontmatterField = (key, label) => ({
  id: `${FM_PREFIX}${key}`,
  label,
  type: "text",
  multiple: false,
  operators: TEXT_OPERATORS,
});
const choiceField = (id, options) => ({
  id,
  label: NAMES[id],
  type: "enum",
  options,
  operators: ["equals"],
});
const wordOptions = (words) =>
  Object.entries(words).map(([value, label]) => ({ value, label }));

/**
 * Field schema for FilterButton. The URL's own frontmatter key and label are
 * passed in so that a link made elsewhere still has a row to show them in: a
 * valid key missing from FRONTMATTER_FIELDS becomes an extra text field, and
 * a label missing from SYSTEM_LABELS becomes an extra option. The two
 * load-based fields are appended only with skill traces.
 */
export function filterFields({
  traces = false,
  frontmatterKey = "",
  label = "",
} = {}) {
  const labels = [...SYSTEM_LABELS];
  if (label && !labels.includes(label)) labels.push(label);
  const keyFields = FRONTMATTER_FIELDS.map((field) =>
    frontmatterField(field.key, field.label),
  );
  if (
    validFrontmatterKey(frontmatterKey) &&
    !FRONTMATTER_CHIP_NAMES.has(frontmatterKey)
  )
    keyFields.push(
      frontmatterField(frontmatterKey, frontmatterName(frontmatterKey)),
    );
  const fields = [
    {
      id: "tag",
      label: NAMES.tag,
      type: "text",
      multiple: false,
      operators: ["in"],
    },
    choiceField("label", labels.map((value) => ({ value, label: value }))),
    ...keyFields,
    choiceField("latest_test", wordOptions(CHIP_VALUE_LABELS.latest_test)),
  ];
  if (!traces) return fields;
  return [
    ...fields,
    choiceField(
      "last_production_change",
      wordOptions(CHIP_VALUE_LABELS.last_production_change),
    ),
    {
      id: "not_loaded_days",
      label: NAMES.not_loaded_days,
      type: "number",
      operators: ["equals"],
    },
  ];
}

/**
 * One entry per set filter, in row and chip order: tag, label, frontmatter,
 * latest test, regression, days. `kind` picks the row type; only text entries
 * carry an operator of their own. The label entry is skipped while
 * `regressed` is set: that label is always production, which the regression
 * entry already implies.
 */
function activeEntries(filters) {
  const entries = [];
  const add = (key, field, kind, value, more = {}) =>
    entries.push({ key, field, kind, value, name: NAMES[field], ...more });
  if (filters.tag) add("tag", "tag", "text", filters.tag, { operator: "in" });
  if (filters.label && !filters.regressed)
    add("label", "label", "choice", filters.label);
  if (filters.frontmatter) {
    const { key, op, value = "" } = filters.frontmatter;
    add("frontmatter", `${FM_PREFIX}${key}`, "text", value, {
      name: frontmatterName(key),
      operator: PANEL_OP.get(op),
    });
  }
  if (filters.latestTestFailed)
    add("latest_test", "latest_test", "choice", "failed");
  if (filters.regressed)
    add("regressed", "last_production_change", "choice", "worse");
  if (filters.noRuntimeLoadDays)
    add("days", "not_loaded_days", "number", String(filters.noRuntimeLoadDays));
  return entries;
}

const ROW_TYPE = { text: "string", choice: "categorical", number: "number" };

// activeEntries as FilterButton `value` rows. A text value stays a plain
// string for the panel's free-text box; an enum value becomes a one-item list.
export function filtersToRows(filters) {
  return activeEntries(filters).map((entry) => ({
    field: entry.field,
    fieldType: ROW_TYPE[entry.kind],
    operator: entry.operator ?? "equals",
    value: entry.kind === "choice" ? [entry.value] : entry.value,
  }));
}

// A row's first value as a trimmed string, "" when there is none.
const rowValue = (value) => {
  const first = Array.isArray(value) ? value[0] : value;
  return first == null ? "" : String(first).trim();
};

// The frontmatter triple for one panel row, or {} when the server would
// refuse it: a bad key, an unknown operator, or a missing or oversized value.
function frontmatterParams(row) {
  if (!row?.op || !validFrontmatterKey(row.key)) return {};
  const match = { frontmatter_key: row.key, frontmatter_op: row.op };
  if (PRESENCE_OPS.has(row.op)) return match;
  return validFrontmatterValue(row.value)
    ? { ...match, frontmatter_value: row.value }
    : {};
}

/**
 * The URL change for the panel's rows, `rows` being null after the panel's
 * own clear. It starts from every PANEL_PARAMS key at null and fills in what
 * the rows ask for. Only the last fm: row counts, since a request carries
 * one frontmatter triple. A regression row writes its flag together with
 * label=production, unless a Label row asks for another label; then the flag
 * stays off.
 */
export function rowsToParams(rows, { traces = false } = {}) {
  const next = nullParams(PANEL_PARAMS);
  let worse = false;
  let lastFrontmatter = null;
  for (const row of rows ?? []) {
    const field = typeof row?.field === "string" ? row.field : "";
    const value = rowValue(row?.value);
    if (field.startsWith(FM_PREFIX)) {
      lastFrontmatter = {
        key: field.slice(FM_PREFIX.length),
        op: API_OP.get(row.operator),
        value,
      };
      continue;
    }
    switch (field) {
      case "tag":
      case "label":
        if (value) next[field] = value;
        break;
      case "latest_test":
        if (value === "failed") next.latest_test_failed = "true";
        break;
      case "last_production_change":
        if (traces && value === "worse") worse = true;
        break;
      case "not_loaded_days":
        if (traces && validLoadDays(value))
          next.no_runtime_load_days = String(Number(value));
        break;
      default:
        break;
    }
  }
  if (worse && (next.label === null || next.label === PRODUCTION)) {
    next.label = PRODUCTION;
    next.regressed_after_last_label_move = "true";
  }
  return { ...next, ...frontmatterParams(lastFrontmatter) };
}

const FILE_TEXT_TOOLTIP = "Searches each skill's latest published version.";

const chipItem = ({ key, field, name, operator, value }, tooltip) => ({
  key,
  column_id: field,
  display_name: name,
  filter_config: {
    filter_type: "text",
    filter_op: operator,
    // A presence match has no value to show.
    filter_value: value === "" ? "" : [value],
  },
  ...(tooltip ? { tooltip } : {}),
});

/**
 * extraFilters items for FilterChips: activeEntries, then the agent, then the
 * file phrase. `key` is what the view passes to chipRemovalParams, and the
 * view also checks it for "agent" and "content". The file chip's tooltip is
 * fixed text: a MUI tooltip is portalled out of the ph-no-capture box that
 * keeps the phrase away from PostHog.
 */
export function filterChips(filters, { content = "" } = {}) {
  const chips = activeEntries(filters).map((entry) =>
    // FilterChips prints "in" with a single value as "=".
    chipItem({ ...entry, operator: entry.operator ?? "in" }),
  );
  if (filters.agentId)
    chips.push(
      chipItem({
        key: "agent",
        field: "used_by_agent_id",
        name: NAMES.used_by_agent_id,
        operator: "in",
        value: filters.agentId,
      }),
    );
  if (content)
    chips.push(
      chipItem(
        {
          key: "content",
          field: "content_search",
          name: NAMES.content_search,
          operator: "contains",
          value: content,
        },
        FILE_TEXT_TOOLTIP,
      ),
    );
  return chips;
}

// Params nulled per chip key. "regressed" takes label with it, or readFilters
// would keep label=production as a filter of its own. "content" has no entry:
// the phrase is view state, and the view clears it.
const CHIP_PARAMS = new Map([
  ["tag", ["tag"]],
  ["label", ["label"]],
  ["frontmatter", FRONTMATTER_FILTER_PARAMS],
  ["latest_test", ["latest_test_failed"]],
  ["regressed", ["regressed_after_last_label_move", "label"]],
  ["days", ["no_runtime_load_days"]],
  ["agent", ["used_by_agent_id"]],
]);

export function chipRemovalParams(key) {
  return nullParams(CHIP_PARAMS.get(key) ?? []);
}

export const clearedFilterParams = () => nullParams(FILTER_PARAMS);

const RETRY_LINE = "Try a different search or clear the filters.";
const FILE_SEARCH_LINE =
  "File text search looks in each skill's latest published version.";
// Empty-list copy per Show entry, for when nothing else narrowed the list.
const SHOW_EMPTY = new Map([
  ["latest_failed", { title: "No skill's latest test failed." }],
  ["worse", { title: "No skill got worse after its last production change." }],
  [
    "not_loaded",
    {
      title:
        "Every skill fetched by an app that reports loads was loaded in the last 7 days.",
      lines: ["Apps that can't report loads aren't counted."],
    },
  ],
]);

/**
 * Title and lines for the empty list. In order of precedence: a typed search;
 * a SHOW_EMPTY entry when no tag, frontmatter, agent or phrase is set; an
 * agent picked alone while Show is on All skills; otherwise the generic
 * title. A searched phrase adds FILE_SEARCH_LINE.
 */
export function noResultsCopy({
  search = "",
  filters,
  content = "",
  show = "all",
  agentName = "",
}) {
  const term = search.trim();
  const fileLines = content ? [FILE_SEARCH_LINE] : [];
  if (term)
    return {
      title: `No skills match "${term}"`,
      lines: [RETRY_LINE, ...fileLines],
    };
  // Nothing but the Show select and the agent picker narrowed the list.
  const showOrAgentOnly = !content && !filters.tag && !filters.frontmatter;
  const showCopy = SHOW_EMPTY.get(show);
  if (showOrAgentOnly && !filters.agentId && showCopy)
    return {
      title: showCopy.title,
      lines: [...(showCopy.lines ?? [RETRY_LINE])],
    };
  if (showOrAgentOnly && filters.agentId && show === "all")
    return {
      title: `${agentName || "This agent"} doesn't use any skills yet.`,
      lines: [RETRY_LINE],
    };
  return {
    title: "No skills match your filters",
    lines: [RETRY_LINE, ...fileLines],
  };
}
